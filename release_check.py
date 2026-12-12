"""Verify the allowlisted distribution in temporary storage, with networking disabled."""
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent
FILES = """
.env.example .gitignore .railwayignore .dockerignore .github/workflows/check.yml
README.md CHANGELOG.md SECURITY.md CONTRIBUTING.md Dockerfile Start.cmd requirements.txt
catalog.json subgroups.json sources/.gitkeep release_check.py
access_policy.py analytics.py analytics_ui.py backup.py backup_export.py bot.py catalog.py
dialogs.py edit_guard.py editor.py group_chat.py keyboards.py message_format.py mobile_ui.py notifications.py
platform_control.py platforms.py profile_display.py role_migrations.py runtime.py schedule.py
service_health.py weekly_report.py source_review.py student_data.py sync.py teacher_homework.py teacher_schedule.py
transport.py vk.py word97.py
tests/test_access_policy.py tests/test_analytics.py tests/test_analytics_bot.py tests/test_delivery_format.py
tests/test_release.py tests/test_study_scenarios.py tests/test_transport_update.py tests/sample.xls
""".split()
SECRET = re.compile(
    r"\b\d{6,}:[a-zA-Z0-9_-]{30,}|vk1\.[\w.-]{32,}|github_pat_[\w]{32,}|gh[pousr]_\w{30,}"
    r"|-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|https?://[^/\s]+:[^/\s]+@"
    r"|[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}|(?i:railway\.internal|users[\\/][^\\/\s]+[\\/])"
)
OFFLINE = """
import sys, unittest, os
sys.path.insert(0, os.getcwd())
def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        raise RuntimeError('Network disabled for release test')
sys.addaudithook(offline)
result = unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))
sys.exit(not result.wasSuccessful() or result.testsRun == 0)
"""


def contents(name):
    path = ROOT / name
    if not path.resolve().is_relative_to(ROOT) or path.is_symlink():
        raise ValueError(f"Unexpected link in {name}")
    if name == "subgroups.json":
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
        for row in rows:
            row["teacher"] = ""
        cleaned = (json.dumps(rows, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        if sha256(cleaned).hexdigest() != "7c977f6e3de5011620bc3a7dc8742b464d8fd5398420655330ce3e70c41c75e9":
            raise ValueError("Review public subgroup overrides before release")
        return cleaned
    data = path.read_bytes()
    if name == "tests/sample.xls":
        if sha256(data).hexdigest() != "ef9e334853e6896810a42ef92dfcdf0e0bf8ad5ae920a32fd4a0cf9e35decc56":
            raise ValueError("Unexpected binary fixture")
        return data
    text = data.decode("utf-8-sig")
    if SECRET.search(text) or "\x00" in text:
        raise ValueError(f"Check distribution content in {name}")
    if name == ".env.example":
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, _, value = line.partition("=")
            switches = {"TELEGRAM_ENABLED", "VK_ENABLED", "ALLOW_NEW_DATABASE"}
            if value and (key not in switches or value not in {"0", "1"}):
                raise ValueError("Nonempty private setting")
    return data


def verify():
    unexpected = {p.name for p in ROOT.glob("*.py")} - set(FILES)
    if unexpected:
        raise ValueError("Review missing modules in distribution manifest")
    payload = io.BytesIO()
    with ZipFile(payload, "w", ZIP_DEFLATED) as archive:
        for name in FILES:
            archive.writestr(name, contents(name))
    with tempfile.TemporaryDirectory() as work, ZipFile(payload) as archive:
        if archive.testzip() or archive.namelist() != FILES:
            raise ValueError("Corrupt or incomplete release")
        archive.extractall(work)
        env = {k:v for k,v in os.environ.items() if not k.startswith(
            ("VK_", "TELEGRAM_", "RAILWAY_", "BACKUP_", "MONITOR_", "RCLONE_"))}
        env["PYTHONUTF8"] = "1"
        subprocess.run([sys.executable, "-B", "-c", OFFLINE], cwd=work, env=env, check=True)
    print(f"Verified {len(FILES)} files")


if __name__ == "__main__":
    verify()
