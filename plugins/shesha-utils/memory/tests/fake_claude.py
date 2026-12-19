"""Stands in for `claude -p` in tests: records how it was called, prints a canned extraction.

FAKE_CLAUDE_REPLY, when set, names a file whose text is printed instead (for replies of another shape). FAKE_CLAUDE_STDIN,
when set, names a file that receives the stdin the fake was given.
"""
import json, os, sys
from pathlib import Path

stdin = sys.stdin.read()
record = Path(os.environ["FAKE_CLAUDE_RECORD"])
with record.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"shmem_child": os.environ.get("SHMEM_CHILD"), "args": sys.argv[1:], "stdin_chars": len(stdin)}) + "\n")
if os.environ.get("FAKE_CLAUDE_STDIN"):
    Path(os.environ["FAKE_CLAUDE_STDIN"]).write_text(stdin, encoding="utf-8")
if os.environ.get("FAKE_CLAUDE_REPLY"):
    print(Path(os.environ["FAKE_CLAUDE_REPLY"]).read_text(encoding="utf-8"))
    sys.exit(0)
print(json.dumps({"summary": "Worked on the loan form and fixed validation.",
                  "notes": [{"type": "gotcha", "title": "Validation hides on subforms", "body": "Subform validation is skipped. password=Sup3rS3cret",
                             "modules": ["Boxfusion.ServiceManagement"], "evidence": "turn 4"},
                            {"type": "bogus", "title": "ignored", "body": "x"}],
                  "observations": [{"type": "discovery", "title": "Subform skips validation on save",
                                    "narrative": "The loan subform never ran its validators when the parent saved.",
                                    "files": ["adminportal/src/forms/loan.json"], "facts": ["validate() is not called on subforms"]},
                                   {"type": "bugfix", "title": "Validate subforms before save",
                                    "narrative": "Added an explicit validate call. token: ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                                    "files": ["backend/src/Loan/LoanAppService.cs", "C:\\repo\\a: b.cs"],
                                    "facts": ["fix lives in LoanAppService", "quote \" and colon: kept"]},
                                   {"type": "nonsense", "title": "dropped"},
                                   {"type": "change", "title": ""}]}))
