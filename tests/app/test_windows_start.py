"""The Windows launcher (``Start Sales Engine.cmd`` + ``scripts/windows/start.ps1``): static safety checks everywhere,
plus a parse check with the real PowerShell parser on Windows (Windows PowerShell 5.1 and PowerShell 7 when present)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CMD = REPO / "Start Sales Engine.cmd"
PS1 = REPO / "scripts" / "windows" / "start.ps1"


def _bytes(path: Path) -> bytes:
    assert path.is_file(), f"{path.relative_to(REPO)} is missing"
    return path.read_bytes()


def _text(path: Path) -> str:
    return _bytes(path).decode("ascii")


@pytest.mark.parametrize("path", [CMD, PS1], ids=["cmd", "ps1"])
def test_launchers_are_ascii_with_crlf_line_endings(path: Path) -> None:
    data = _bytes(path)
    # Windows PowerShell 5.1 reads a BOM-less script in the ANSI code page: ASCII keeps it identical everywhere.
    assert all(byte < 128 for byte in data), f"{path.name} must be ASCII only"
    assert not data.startswith(b"\xef\xbb\xbf")
    # .gitattributes checks both out with CRLF on every platform (cmd.exe misreads labels in LF batch files).
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n"), f"{path.name} must use CRLF line endings"


def test_gitattributes_pin_the_line_endings() -> None:
    lines = {line.strip() for line in (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()}
    assert {"*.cmd text eol=crlf", "*.ps1 text eol=crlf", "deploy/vps/sales-engine text eol=lf"} <= lines


def test_cmd_runs_the_script_and_keeps_the_window_open_on_errors() -> None:
    text = _text(CMD)
    assert text.startswith("@echo off\r\n")
    assert '-NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\\windows\\start.ps1" %*' in text
    # Windows PowerShell from System32, not whatever "powershell" the current folder might hold.
    assert "%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" in text
    assert "if errorlevel 1 goto :failed" in text and text.count("pause") >= 2
    # Started from inside the zip (only this file extracted): explain instead of failing obscurely.
    assert 'if not exist "%~dp0scripts\\windows\\start.ps1"' in text and "Extract All" in text


def test_script_avoids_powershell_7_only_syntax() -> None:
    code = "\n".join(line for line in _text(PS1).splitlines() if not line.lstrip().startswith("#"))
    for token in ("&&", "||", "??", "?."):
        assert token not in code, f"start.ps1 must run in Windows PowerShell 5.1: no {token!r}"
    assert not re.search(r"\$\w+\s+\?\s+\S+\s+:\s", code), "no ternary operator (PowerShell 7 only)"
    assert "Set-StrictMode -Version 2.0" in code and "$ErrorActionPreference = 'Stop'" in code


def test_script_checks_python_and_installs_only_when_requirements_change() -> None:
    text = _text(PS1)
    assert "$MinPython = [version]'3.12'" in text and "$version -lt $MinPython" in text
    assert "@('-3.12')" in text and "https://www.python.org/downloads/" in text
    assert "'.wse-requirements.sha256'" in text and "SHA256" in text
    assert "(Read-SavedHash $HashFile) -eq $Wanted" in text
    for name in ("requirements.txt", "requirements-app.txt"):
        assert f"'{name}'" in text
    # The hash is written only after pip succeeded.
    assert text.index("if ($pipCode -ne 0)") < text.index("WriteAllText($HashFile")


def test_script_never_overwrites_settings_nor_creates_or_prints_keys() -> None:
    text = _text(PS1)
    assert "[System.IO.File]::Copy($EnvExample, $EnvFile, $false)" in text  # throws instead of overwriting
    assert "Test-Path -LiteralPath $EnvFile" in text
    # Same-PC use needs no key: the script never writes, generates or shows one.
    assert "API_TOKEN=" not in text
    for generator in ("token_urlsafe", "RandomNumberGenerator", "New-Guid", "GetRandom", "Get-Random"):
        assert generator not in text
    # The settings file's text is never sent to the screen.
    for line in text.splitlines():
        if "$envText" in line:
            assert not re.search(r"Write-(Host|Info|Note|Output)|Stop-Start|echo", line), line
    assert "Get-Content" not in text
    # Loopback only: the engine is never exposed to the network from this script.
    assert "--host 127.0.0.1" in text and "0.0.0.0" not in text  # noqa: S104


def test_allow_dashboard_accepts_only_exact_https_origins() -> None:
    text = _text(PS1)
    match = re.search(r"\$value -notmatch '([^']+)'", text)
    assert match, "ConvertTo-Origin must validate the address"
    pattern = re.compile(match.group(1), re.IGNORECASE)
    for good in ("https://my-project.pages.dev", "https://dash.example.com:8443"):
        assert pattern.fullmatch(good), good
    for bad in ("http://my-project.pages.dev", "https://x.pages.dev/path", "https://*.pages.dev", "javascript:alert(1)",
                "https://a.pages.dev,https://evil.example", "https://a.pages.dev\nAPI_TOKEN"):
        assert not pattern.fullmatch(bad), bad


def test_other_ports_make_links_with_that_port_only_when_nothing_else_is_set() -> None:
    text = _text(PS1)
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    # Exported for the engine started from this window, before it starts, and only under the default condition:
    # another port, no PUBLIC_BASE_URL in this window's environment, and .env leaving it unset or at port 8000.
    assignment = '$env:PUBLIC_BASE_URL = "http://localhost:$Port"'
    assert code.count(assignment) == 1 and code.count("$env:PUBLIC_BASE_URL =") == 1
    assert code.index(assignment) < code.index("-m uvicorn api.main:app")
    block = code[code.index("$BaseUrlForPort = $false"):code.index(assignment)]
    assert "if ($Port -ne 8000 -and [string]::IsNullOrEmpty($env:PUBLIC_BASE_URL)) {" in block
    assert "Get-SettingValue $EnvFile 'PUBLIC_BASE_URL'" in block
    assert "if (Test-DefaultBaseUrl $configuredBaseUrl) {" in block
    # .env is never changed for it (a later start without -Port would be wrong), and PREVIEW_BASE_URL is left alone.
    assert "PUBLIC_BASE_URL=" not in text and "$env:PREVIEW_BASE_URL =" not in code
    # The pairing hint works from a second window, which does not inherit the variable: type the code itself.
    assert "type the code itself on the connect screen at $LocalUrl" in text


# The launcher used with options, in every place that shows it: '.\"Start Sales Engine.cmd" -Option' works in both
# Command Prompt and PowerShell (the default terminal on Windows 11); the bare quoted form fails in PowerShell.
LAUNCHER_DOCS = [REPO / "README.md", REPO / "docs" / "CLOUDFLARE_PAGES.md", REPO / "docs" / "DEPLOY_VPS.md",
                 REPO / "docs" / "CAMPAIGN_APP.md", PS1, CMD]
LAUNCHER_WITH_OPTIONS = re.compile(r'(?P<before>.{0,3})"Start Sales Engine\.cmd`?"[ \t]+-[A-Za-z]')


def test_every_launcher_command_with_options_works_in_powershell_and_cmd() -> None:
    found = 0
    for path in LAUNCHER_DOCS:
        text = path.read_text(encoding="utf-8")
        for match in LAUNCHER_WITH_OPTIONS.finditer(text):
            found += 1
            assert match.group("before").endswith((".\\", ".\\`")), f"{path.name}: {match.group(0)!r}"
        if "Start Sales Engine.cmd" in text and LAUNCHER_WITH_OPTIONS.search(text):
            # Where a command is shown, so is how to open a window for it.
            assert "Command Prompt or PowerShell" in text, path.name
            assert "Open in Terminal" in text or path == CMD, path.name
    assert found >= 6  # README, CLOUDFLARE_PAGES.md, the .EXAMPLE, both port messages, the .cmd comment


def _ps_function(name: str) -> str:
    match = re.search(rf"(?ms)^function {re.escape(name)}\b.*?^\}}\r?$", _text(PS1))
    assert match, f"start.ps1 has no function {name}"
    return match.group(0)


@pytest.mark.skipif(sys.platform != "win32", reason="runs start.ps1's functions in PowerShell on Windows")
def test_settings_reader_and_default_address_check_in_every_installed_powershell(tmp_path: Path) -> None:
    shells = _powershells()
    if not shells:
        pytest.skip("no PowerShell found")
    files = {
        "later.env": "# PUBLIC_BASE_URL=https://commented.example\nPUBLIC_BASE_URL=http://localhost:8000\n"
                     'export PUBLIC_BASE_URL = "https://engine.example.com"  # the last one wins\n'
                     "PUBLIC_BASE_URLX=https://other.example\n",
        "empty.env": "API_TOKEN=x\nPUBLIC_BASE_URL=\n",
        "comment.env": "PUBLIC_BASE_URL=http://127.0.0.1:8000/ # default\n",
        "single.env": "PUBLIC_BASE_URL='http://LOCALHOST:8000'\n",
        "bom.env": "﻿PUBLIC_BASE_URL=https://bom.example\n",
        "unset.env": "DRY_RUN=true\n",
    }
    for name, body in files.items():
        (tmp_path / name).write_bytes(body.encode("utf-8"))
    script = "\n".join([
        _ps_function("Get-SettingValue"), _ps_function("Test-DefaultBaseUrl"),
        "$folder = $env:WSE_TEST_DIR",
        f"foreach ($name in @({', '.join(repr(name) for name in files)})) {{",
        "    $value = Get-SettingValue (Join-Path $folder $name) 'PUBLIC_BASE_URL'",
        "    Write-Output ('{0}|{1}|{2}' -f $name, $value, (Test-DefaultBaseUrl $value))",
        "}",
        "foreach ($value in @('http://localhost:8010', 'https://engine.example.com', 'http://localhost:8000/x',",
        "                     'http://localhost:80000', 'HTTP://LocalHost:8000/')) {",
        "    Write-Output ('value|{0}|{1}' -f $value, (Test-DefaultBaseUrl $value))",
        "}",
    ])
    (tmp_path / "check.ps1").write_bytes(script.replace("\n", "\r\n").encode("ascii"))
    expected = ["later.env|https://engine.example.com|False", "empty.env||True",
                "comment.env|http://127.0.0.1:8000/|True", "single.env|http://LOCALHOST:8000|True",
                "bom.env|https://bom.example|False", "unset.env||True",
                "value|http://localhost:8010|False", "value|https://engine.example.com|False",
                "value|http://localhost:8000/x|False", "value|http://localhost:80000|False",
                "value|HTTP://LocalHost:8000/|True"]
    for shell in shells:
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                                 str(tmp_path / "check.ps1")], capture_output=True, text=True, timeout=120,
                                env={**os.environ, "WSE_TEST_DIR": str(tmp_path)})
        assert result.returncode == 0, f"{shell}: {result.stderr}"
        assert result.stdout.split() == expected, f"{shell}: {result.stdout}"


@pytest.mark.skipif(sys.platform != "win32", reason="the PowerShell parser check runs on Windows")
def test_documented_launcher_commands_parse_in_every_installed_powershell() -> None:
    shells = _powershells()
    if not shells:
        pytest.skip("no PowerShell found")
    # With the placeholder filled in, as the reader does (a bare '<' is an operator in both shells).
    commands = sorted({match.group(0).replace("<project>", "my-project")
                       for path in (REPO / "README.md", REPO / "docs" / "CLOUDFLARE_PAGES.md")
                       for match in re.finditer(r'\.\\"Start Sales Engine\.cmd"[^`\r\n]*',
                                                path.read_text(encoding="utf-8"))})
    assert commands
    check = ("$t = $null; $e = $null; "
             "[void][System.Management.Automation.Language.Parser]::ParseInput($env:WSE_COMMAND, [ref]$t, [ref]$e); "
             "foreach ($x in $e) { Write-Output $x.Message }; exit $e.Count")
    for shell in shells:
        for command in commands + ['"Start Sales Engine.cmd" -Port 8010']:
            result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", check], capture_output=True,
                                    text=True, timeout=120, env={**os.environ, "WSE_COMMAND": command})
            # The bare quoted form is the control: PowerShell rejects it ("Unexpected token '-Port'").
            assert (result.returncode == 0) == command.startswith(".\\"), f"{shell} {command}: {result.stdout}"


def _powershells() -> list[str]:
    found: list[str] = []
    for name in ("powershell", "pwsh"):
        exe = shutil.which(name)
        if exe:
            found.append(exe)
    return found


@pytest.mark.skipif(sys.platform != "win32", reason="the PowerShell parser check runs on Windows")
def test_script_parses_in_every_installed_powershell() -> None:
    shells = _powershells()
    if not shells:
        pytest.skip("no PowerShell found")
    check = ("$t = $null; $e = $null; "
             "[void][System.Management.Automation.Language.Parser]::ParseFile($env:WSE_PS1, [ref]$t, [ref]$e); "
             "foreach ($x in $e) { Write-Output ('{0}: {1}' -f $x.Extent.StartLineNumber, $x.Message) }; "
             "exit $e.Count")
    for shell in shells:
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", check], capture_output=True,
                                text=True, timeout=120, env={**os.environ, "WSE_PS1": str(PS1)})
        assert result.returncode == 0, f"{shell}: {result.stdout}{result.stderr}"
