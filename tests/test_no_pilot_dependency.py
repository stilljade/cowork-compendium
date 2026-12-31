import ast
import re
import unittest
from pathlib import Path


class NoPilotDependencyTests(unittest.TestCase):
    def test_core_has_no_pilot_dependencies(self):
        forbidden = re.compile(
            r"\b(?:decision_pilot|delivery_pilot|delivery_eval|delivery_live|sync_pilots|pilot_sync|"
            r"ablation_gate|ablation_evidence|annotation_audit|historical_invariants|project_goals)\b"
            r"|code-first-ops[/\\.]+scripts\b"
        )
        sources = sorted((Path(__file__).resolve().parents[1] / "src" / "cowork").rglob("*.py"))
        self.assertTrue(sources)
        for path in sources:
            tree = ast.parse(path.read_bytes(), filename=str(path))
            literals = []
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    self.assertNotRegex(ast.unparse(node), forbidden, f"{path}:{node.lineno}")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    literals.append((node.lineno, node.col_offset, node.value))
            self.assertNotRegex("/".join(value for _, _, value in sorted(literals)), forbidden, str(path))
