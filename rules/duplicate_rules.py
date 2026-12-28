"""Détection des doublons binaires exacts.

Les photos sans ``sha256_full`` sont ignorées ; la détection est
désactivable via ``detect_exact_duplicates`` (défaut : activée).
"""

from __future__ import annotations

from collections import defaultdict

from core.models import PhotoRecord, RuleContext, Scope, Severity
from rules.base_rule import BaseRule
from rules.messages import message_for


class DuplicateExactRule(BaseRule):
    """Un signalement par groupe d'au moins 2 fichiers de même
    ``sha256_full``, triés par empreinte croissante.
    """

    rule_id = "duplicate_exact"
    scope = Scope.DATASET
    severity = Severity.AVERTISSEMENT

    def evaluate(self, context: RuleContext) -> tuple:
        if not bool(self.analysis_config(context).get("detect_exact_duplicates", True)):
            return ()
        by_hash: dict[str, list[PhotoRecord]] = defaultdict(list)
        for photo in context.photos:
            if photo.sha256_full:
                by_hash[photo.sha256_full].append(photo)
        findings = []
        for sha256_full, group in sorted(by_hash.items()):
            if len(group) < 2:
                continue
            findings.append(
                self.finding(
                    message=message_for(self.rule_id, count=len(group)),
                    details={
                        "sha256_full": sha256_full,
                        "files": tuple(p.relative_path for p in group),
                        "size_bytes": group[0].size_bytes,
                    },
                    affected_files=[p.relative_path for p in group],
                )
            )
        return tuple(findings)