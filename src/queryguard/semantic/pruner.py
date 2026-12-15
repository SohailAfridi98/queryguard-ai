"""Deterministic schema and semantic-metric pruner (zero LLM calls)."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from typing import Final

from pydantic import BaseModel, Field

from queryguard.db.introspect import SchemaCatalog, TableInfo
from queryguard.semantic.layer import JoinRelationship, MetricDefinition, SemanticLayer

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+")

_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a",
        "about",
        "across",
        "after",
        "all",
        "along",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "between",
        "both",
        "but",
        "by",
        "can",
        "compute",
        "calculate",
        "count",
        "defined",
        "did",
        "do",
        "does",
        "during",
        "each",
        "every",
        "excluding",
        "exist",
        "find",
        "for",
        "from",
        "get",
        "give",
        "has",
        "have",
        "having",
        "highest",
        "how",
        "identify",
        "if",
        "in",
        "include",
        "including",
        "into",
        "is",
        "it",
        "its",
        "least",
        "list",
        "lowest",
        "many",
        "me",
        "most",
        "much",
        "my",
        "never",
        "no",
        "non",
        "not",
        "null",
        "number",
        "of",
        "on",
        "one",
        "only",
        "or",
        "ordered",
        "our",
        "over",
        "per",
        "plus",
        "recorded",
        "show",
        "single",
        "some",
        "than",
        "that",
        "the",
        "their",
        "them",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "top",
        "total",
        "using",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "with",
        "within",
        "without",
    }
)

# Generic words that appear in many column/metric names and should not trigger
# single-token matches on their own (they still work inside multi-word phrases).
_GENERIC_COLUMN_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "amount",
        "avg",
        "average",
        "category",
        "count",
        "created",
        "date",
        "day",
        "end",
        "gross",
        "id",
        "mean",
        "minus",
        "month",
        "monthly",
        "name",
        "net",
        "pct",
        "percent",
        "percentage",
        "quarter",
        "quarterly",
        "rate",
        "revenue",
        "score",
        "start",
        "status",
        "sum",
        "tier",
        "time",
        "times",
        "unit",
        "usd",
        "value",
        "year",
        "yearly",
    }
)


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _singularize(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return f"{token[:-3]}y"
    if len(token) > 3 and (
        token.endswith("ses")
        or token.endswith("xes")
        or token.endswith("zes")
        or token.endswith("ches")
        or token.endswith("shes")
    ):
        return token[:-2]
    if (
        len(token) > 3
        and token.endswith("s")
        and not token.endswith("ss")
        and not token.endswith("us")
        and not token.endswith("is")
    ):
        return token[:-1]
    return token


def _normalized_tokens(text: str) -> list[str]:
    return [_singularize(tok) for tok in _tokenize(text)]


def _normalized_phrase(text: str) -> str:
    return " ".join(_normalized_tokens(text))


def _contains_phrase(padded_haystack: str, phrase: str) -> bool:
    if not phrase:
        return False
    return f" {phrase} " in padded_haystack


class PrunedContext(BaseModel):
    """Result of deterministic schema and semantic-metric pruning for a user question."""

    question: str
    selected_tables: list[TableInfo]
    total_tables: int
    matched_metrics: list[MetricDefinition] = Field(default_factory=list)
    relevant_joins: list[JoinRelationship] = Field(default_factory=list)
    bridge_tables: list[str] = Field(default_factory=list)
    fallback_used: bool = False

    @property
    def selected_table_names(self) -> list[str]:
        """Ordered list of selected table names."""
        return [table.name for table in self.selected_tables]

    @property
    def matched_metric_names(self) -> list[str]:
        """Ordered list of matched canonical metric names."""
        return [metric.name for metric in self.matched_metrics]

    @property
    def reduction_pct(self) -> float:
        """Percentage of tables pruned compared to the full catalog."""
        if self.total_tables <= 0:
            return 0.0
        return round((1.0 - (len(self.selected_tables) / self.total_tables)) * 100.0, 2)

    def to_prompt_text(self) -> str:
        """Render selected table DDLs, matched metric definitions, and canonical joins."""
        sections: list[str] = [SchemaCatalog(tables=self.selected_tables).to_prompt_text()]

        if self.matched_metrics:
            metric_lines = ["### Business Metric Definitions"]
            metric_lines.extend(metric.to_prompt_line() for metric in self.matched_metrics)
            sections.append("\n".join(metric_lines))

        if self.relevant_joins:
            join_lines = ["### Canonical Join Relationships"]
            join_lines.extend(join.to_prompt_line() for join in self.relevant_joins)
            sections.append("\n".join(join_lines))

        return "\n\n".join(section for section in sections if section)


class SchemaPruner:
    """Deterministic schema and business-metric pruner using lexical & join-graph rules."""

    def __init__(
        self,
        catalog: SchemaCatalog | None = None,
        semantic_layer: SemanticLayer | None = None,
    ) -> None:
        self._default_catalog = catalog
        self._default_semantic_layer = semantic_layer

    def __call__(
        self,
        question: str,
        catalog: SchemaCatalog | None = None,
        semantic_layer: SemanticLayer | None = None,
    ) -> PrunedContext:
        return self.prune(question, catalog=catalog, semantic_layer=semantic_layer)

    def prune(
        self,
        question: str,
        catalog: SchemaCatalog | None = None,
        semantic_layer: SemanticLayer | None = None,
    ) -> PrunedContext:
        """Select relevant tables, canonical metrics, and join bridges for ``question``."""
        active_catalog = catalog or self._default_catalog
        active_semantic = semantic_layer or self._default_semantic_layer
        if active_catalog is None:
            raise ValueError("catalog must be provided to SchemaPruner.prune")
        if active_semantic is None:
            active_semantic = SemanticLayer()

        all_tables = list(active_catalog.tables)
        total_tables = len(all_tables)
        if total_tables == 0:
            return PrunedContext(
                question=question,
                selected_tables=[],
                total_tables=0,
                matched_metrics=[],
                relevant_joins=[],
                bridge_tables=[],
                fallback_used=False,
            )

        catalog_by_name: dict[str, TableInfo] = {t.name.lower(): t for t in all_tables}
        catalog_order: list[str] = [t.name.lower() for t in all_tables]

        q_tokens = _normalized_tokens(question)
        q_token_set = set(q_tokens)
        q_padded = f" {' '.join(q_tokens)} " if q_tokens else " "

        # 1. Match business metrics (name, display_name, synonyms, and high-overlap descriptions)
        matched_metrics = self._match_metrics(q_padded, q_token_set, active_semantic)

        selected_names: set[str] = set()
        for metric in matched_metrics:
            for table_name in metric.tables:
                lowered = table_name.lower()
                if lowered in catalog_by_name:
                    selected_names.add(lowered)

        # 2. Match table names directly (full name or distinctive compound parts like "ticket")
        table_token_freq: dict[str, int] = defaultdict(int)
        table_parts: dict[str, list[str]] = {}
        for table in all_tables:
            parts = _normalized_tokens(table.name)
            table_parts[table.name.lower()] = parts
            for part in set(parts):
                table_token_freq[part] += 1

        for table in all_tables:
            t_name = table.name.lower()
            parts = table_parts[t_name]
            full_phrase = " ".join(parts)
            if _contains_phrase(q_padded, full_phrase):
                selected_names.add(t_name)
                continue

            for part in parts:
                if (
                    len(part) >= 4
                    and part not in _STOPWORDS
                    and part not in _GENERIC_COLUMN_TOKENS
                    and table_token_freq[part] == 1
                    and part in q_token_set
                ):
                    selected_names.add(t_name)
                    break

        # 3. Match column names (disambiguating shared columns like status/category/plan_tier)
        col_tables: dict[str, set[str]] = defaultdict(set)
        col_token_tables: dict[str, set[str]] = defaultdict(set)
        for table in all_tables:
            t_name = table.name.lower()
            for col in table.columns:
                c_phrase = _normalized_phrase(col.name)
                if c_phrase:
                    col_tables[c_phrase].add(t_name)
                for tok in _normalized_tokens(col.name):
                    if (
                        len(tok) >= 4
                        and tok not in _STOPWORDS
                        and tok not in _GENERIC_COLUMN_TOKENS
                    ):
                        col_token_tables[tok].add(t_name)

        ambiguous_col_hits: list[set[str]] = []
        for col_phrase, owning_tables in col_tables.items():
            if not _contains_phrase(q_padded, col_phrase):
                continue
            if len(owning_tables) == 1:
                selected_names.update(owning_tables)
            else:
                ambiguous_col_hits.append(owning_tables)

        for tok, owning_tables in col_token_tables.items():
            if len(owning_tables) == 1 and tok in q_token_set:
                selected_names.update(owning_tables)

        # 4. Match distinctive categorical sample values (e.g., 'APAC', 'Critical', 'churned')
        sample_val_tables: dict[str, set[str]] = defaultdict(set)
        for table in all_tables:
            t_name = table.name.lower()
            for col in table.columns:
                for val in col.sample_values:
                    if isinstance(val, str):
                        phrase = _normalized_phrase(val)
                        if len(phrase) >= 3 and phrase not in _STOPWORDS:
                            sample_val_tables[phrase].add(t_name)

        for val_phrase, owning_tables in sample_val_tables.items():
            if len(owning_tables) == 1 and _contains_phrase(q_padded, val_phrase):
                selected_names.update(owning_tables)

        # 5. Resolve ambiguous shared-column hits only if none of their candidate tables
        # were already selected by a stronger signal.
        for candidate_tables in ambiguous_col_hits:
            if not (candidate_tables & selected_names):
                selected_names.update(candidate_tables)

        # 6. Safe fallback to full catalog when no tables matched with confidence
        fallback_used = False
        bridge_tables: list[str] = []

        if not selected_names:
            fallback_used = True
            selected_names = set(catalog_order)
        elif len(selected_names) >= 2:
            # 7. Preserve join-bridge tables so selected tables form a connected join graph
            selected_names, bridge_tables = self._connect_via_bridges(
                selected_names=selected_names,
                catalog_tables=set(catalog_order),
                joins=active_semantic.joins,
            )

        ordered_selected_tables = [
            catalog_by_name[name] for name in catalog_order if name in selected_names
        ]
        relevant_joins = active_semantic.joins_for_tables(selected_names)

        return PrunedContext(
            question=question,
            selected_tables=ordered_selected_tables,
            total_tables=total_tables,
            matched_metrics=matched_metrics,
            relevant_joins=relevant_joins,
            bridge_tables=sorted(bridge_tables),
            fallback_used=fallback_used,
        )

    def _match_metrics(
        self,
        q_padded: str,
        q_token_set: set[str],
        semantic_layer: SemanticLayer,
    ) -> list[MetricDefinition]:
        matched: list[MetricDefinition] = []
        for metric in semantic_layer.metrics:
            if self._metric_matches(q_padded, q_token_set, metric):
                matched.append(metric)
        return matched

    @staticmethod
    def _metric_matches(
        q_padded: str,
        q_token_set: set[str],
        metric: MetricDefinition,
    ) -> bool:
        candidate_phrases = [metric.name, metric.display_name, *metric.synonyms]
        for raw_phrase in candidate_phrases:
            norm = _normalized_phrase(raw_phrase)
            if norm and _contains_phrase(q_padded, norm):
                return True

        # Description overlap fallback: require high domain-token recall so generic words
        # never cause false positives across unrelated metrics.
        desc_tokens = {
            tok
            for tok in _normalized_tokens(metric.description)
            if len(tok) >= 3 and tok not in _STOPWORDS and tok not in _GENERIC_COLUMN_TOKENS
        }
        if len(desc_tokens) >= 2:
            overlap = desc_tokens & q_token_set
            if len(overlap) >= 2 and (len(overlap) / len(desc_tokens)) >= 0.65:
                return True

        return False

    @staticmethod
    def _connect_via_bridges(
        *,
        selected_names: set[str],
        catalog_tables: set[str],
        joins: list[JoinRelationship],
    ) -> tuple[set[str], list[str]]:
        """Add shortest-path intermediate bridge tables to connect all selected tables."""
        adjacency: dict[str, set[str]] = defaultdict(set)
        for join in joins:
            left = join.left_table.lower()
            right = join.right_table.lower()
            if left in catalog_tables and right in catalog_tables:
                adjacency[left].add(right)
                adjacency[right].add(left)

        if not adjacency:
            return selected_names, []

        included = set(selected_names)
        bridges: set[str] = set()

        def _reachable_within(start: str, allowed: set[str]) -> set[str]:
            visited: set[str] = {start}
            queue: deque[str] = deque([start])
            while queue:
                curr = queue.popleft()
                for nxt in sorted(adjacency.get(curr, ())):
                    if nxt in allowed and nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
            return visited

        seed_node = min(selected_names)
        reached = _reachable_within(seed_node, included)

        while True:
            unreached = selected_names - reached
            if not unreached:
                break

            # Multi-source BFS over the full join graph from currently reached tables
            parent: dict[str, str | None] = {node: None for node in sorted(reached)}
            queue: deque[str] = deque(sorted(reached))
            found_target: str | None = None

            while queue and found_target is None:
                curr = queue.popleft()
                for nxt in sorted(adjacency.get(curr, ())):
                    if nxt not in parent:
                        parent[nxt] = curr
                        if nxt in unreached:
                            found_target = nxt
                            break
                        queue.append(nxt)

            if found_target is None:
                # No join path exists in the semantic layer between these components
                break

            # Reconstruct path and record intermediate bridge tables
            node: str | None = found_target
            while node is not None:
                if node not in included:
                    included.add(node)
                    bridges.add(node)
                node = parent.get(node)

            reached = _reachable_within(seed_node, included)

        return included, sorted(bridges)
