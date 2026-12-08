#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SENSOR_DIR = ROOT / ".sensor"
BASELINE_PATH = SENSOR_DIR / "baseline.json"
PYLINTRC = SENSOR_DIR / "pylintrc"
LOG_PATH = ROOT / ".git" / "sensor.log"
TAG = "sensor-baseline"
DESIGN_SYMBOLS = {
    "too-complex",
    "too-many-branches",
    "too-many-statements",
    "too-many-return-statements",
    "too-many-locals",
    "too-many-nested-blocks",
}
SILENCERS = ("pylint: disable", "noqa", "type: ignore", "NOSONAR", "pragma: no cover")
ALLOWED_OUTSIDE_ARTIFACTS = {"coverage.xml", "junit.xml"}


def rel(path: str | Path) -> str:
    p = Path(path)
    try:
        return str(p.resolve().relative_to(ROOT))
    except Exception:
        return str(p)


def run(cmd: list[str], *, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)


def fail(issues: list[dict[str, Any]], what: str, where: str, expected: str, obtained: str) -> None:
    issues.append({"what": what, "where": where, "expected": expected, "obtained": obtained})


def tag_exists() -> tuple[bool, str]:
    cp = run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{TAG}"])
    if cp.returncode == 0:
        return True, ""
    if cp.returncode == 1:
        return False, "ausente"
    detail = (cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}")
    return False, f"ausente/erro ({detail})"


def ensure_tag_present(issues: list[dict[str, Any]], check_name: str) -> bool:
    exists, detail = tag_exists()
    if exists:
        return True
    fail(
        issues,
        f"{check_name}: tag {TAG} ausente",
        f"git tag {TAG}",
        f"tag {TAG} presente",
        detail,
    )
    return False


def load_humanize_graph() -> tuple[int, int, str]:
    src = (ROOT / "arrow/arrow.py").read_text(encoding="utf-8")
    tree = compile(src, "arrow/arrow.py", "exec", ast.PyCF_ONLY_AST)
    import mccabe

    visitor = mccabe.PathGraphingAstVisitor()
    visitor.preorder(tree, visitor)
    for graph in visitor.graphs.values():
        if graph.entity == "Arrow.humanize":
            return int(graph.lineno), int(graph.complexity()), graph.entity
    raise RuntimeError("Função Arrow.humanize não encontrada em arrow/arrow.py")


def pylint_json() -> list[dict[str, Any]]:
    cmd = [sys.executable, "-m", "pylint", "arrow", "--rcfile", str(PYLINTRC), "-f", "json"]
    cp = run(cmd)
    out = cp.stdout.strip()
    if not out:
        if cp.returncode == 0:
            return []
        raise RuntimeError(f"Falha ao executar pylint: {cp.stderr.strip() or cp.stdout.strip()}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Saída JSON inválida do pylint: {e}\n{out[:500]}")
    if not isinstance(data, list):
        raise RuntimeError("Saída JSON do pylint não é uma lista")
    return data


def check_c1(issues: list[dict[str, Any]]) -> None:
    line, complexity, func = load_humanize_graph()
    if complexity > 10:
        fail(
            issues,
            "C1: complexidade McCabe de Arrow.humanize acima do limite",
            f"arrow/arrow.py:{line} ({func})",
            "<= 10",
            str(complexity),
        )


def check_c2(issues: list[dict[str, Any]], messages: list[dict[str, Any]]) -> None:
    for msg in messages:
        if msg.get("obj") != "Arrow.humanize":
            continue
        symbol = msg.get("symbol")
        if symbol in {"too-many-branches", "too-many-statements"}:
            path = rel(msg.get("path", "arrow/arrow.py"))
            line = msg.get("line", "?")
            fail(
                issues,
                f"C2: Pylint acusou {symbol} em Arrow.humanize",
                f"{path}:{line} (Arrow.humanize)",
                "sem too-many-branches e sem too-many-statements",
                f"{symbol} ({msg.get('message', '')})",
            )


def design_key(msg: dict[str, Any]) -> str:
    return f"{rel(msg.get('path',''))}|{msg.get('obj','')}|{msg.get('symbol','')}"


def build_baseline(messages: list[dict[str, Any]]) -> dict[str, Any]:
    design: dict[str, int] = {}
    other: dict[str, int] = {}
    for msg in messages:
        symbol = str(msg.get("symbol", ""))
        if symbol in DESIGN_SYMBOLS:
            k = design_key(msg)
            design[k] = design.get(k, 0) + 1
        else:
            other[symbol] = other.get(symbol, 0) + 1
    return {
        "version": 1,
        "design": dict(sorted(design.items())),
        "other": dict(sorted(other.items())),
    }


def parse_added_lines(diff_text: str) -> dict[str, set[int]]:
    added: dict[str, set[int]] = {}
    current_file: str | None = None
    current_new_line: int | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:]
            current_new_line = None
            continue
        if raw.startswith("@@ "):
            try:
                plus = raw.split(" ")[2]  # +c,d
                start = plus[1:].split(",")[0]
                current_new_line = int(start)
            except Exception:
                current_new_line = None
            continue
        if raw.startswith("--- ") or raw.startswith("+++ "):
            continue
        if raw.startswith("+"):
            if current_file is not None and current_new_line is not None:
                added.setdefault(current_file, set()).add(current_new_line)
                current_new_line += 1
            continue
        if raw.startswith("-"):
            continue
        # context lines (should not appear with -U0, but be safe)
        if current_new_line is not None:
            current_new_line += 1
    return added


def get_added_lines_since_tag() -> tuple[dict[str, set[int]] | None, str | None]:
    cp = run(["git", "diff", "-U0", TAG, "--", "arrow"])
    if cp.returncode != 0:
        detail = cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}"
        return None, detail
    return parse_added_lines(cp.stdout), None


def msg_on_added_line(msg: dict[str, Any], added: dict[str, set[int]] | None) -> bool:
    if added is None:
        return False
    path = rel(msg.get("path", ""))
    line = msg.get("line")
    if not isinstance(line, int):
        return False
    return line in added.get(path, set())


def format_msg_location(msg: dict[str, Any]) -> str:
    path = rel(msg.get("path", "arrow/"))
    line = msg.get("line", "?")
    obj = msg.get("obj", "") or "<module>"
    text = str(msg.get("message", "")).strip()
    return f"{path}:{line} ({obj}) - {text}"


def check_c3(issues: list[dict[str, Any]], messages: list[dict[str, Any]]) -> None:
    if not BASELINE_PATH.exists():
        fail(
            issues,
            "C3: baseline ausente",
            str(rel(BASELINE_PATH)),
            "arquivo .sensor/baseline.json existente (gere com --baseline)",
            "ausente",
        )
        return
    expected = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    expected_design = expected.get("design", {})
    expected_other = expected.get("other", {})

    # design: by file+function+type
    current_design: dict[str, list[dict[str, Any]]] = {}
    for msg in messages:
        symbol = str(msg.get("symbol", ""))
        if symbol in DESIGN_SYMBOLS:
            current_design.setdefault(design_key(msg), []).append(msg)
    for key, msgs in sorted(current_design.items()):
        got = len(msgs)
        exp = int(expected_design.get(key, 0))
        if got > exp:
            sample = msgs[0]
            path, obj, symbol = key.split("|", 2)
            line = sample.get("line", "?")
            fail(
                issues,
                f"C3: novo alerta de design ({symbol}) acima da baseline",
                f"{path}:{line} ({obj})",
                f"<= {exp} ocorrência(s) para arquivo+função+tipo",
                f"{got} ocorrência(s); exemplo: {sample.get('message','')}",
            )

    # other: by count per type in package
    added, added_err = get_added_lines_since_tag()
    current_other: dict[str, list[dict[str, Any]]] = {}
    for msg in messages:
        symbol = str(msg.get("symbol", ""))
        if symbol not in DESIGN_SYMBOLS:
            current_other.setdefault(symbol, []).append(msg)
    for symbol, msgs in sorted(current_other.items()):
        got = len(msgs)
        exp = int(expected_other.get(symbol, 0))
        if got > exp:
            added_msgs = [m for m in msgs if msg_on_added_line(m, added)]
            chosen = added_msgs if added_msgs else msgs
            locations = [format_msg_location(m) for m in chosen[:5]]
            if added is None:
                locations_note = f" (não foi possível filtrar linhas adicionadas desde {TAG}: {added_err})"
            elif added_msgs:
                locations_note = " (ocorrências em linhas ADICIONADAS desde a tag)"
            else:
                locations_note = " (nenhuma em linha adicionada; mostrando ocorrências existentes)"
            where = "; ".join(locations) + locations_note
            fail(
                issues,
                f"C3: contagem de alerta não-design ({symbol}) acima da baseline",
                where,
                f"<= {exp}",
                str(got),
            )


def check_c4(issues: list[dict[str, Any]]) -> None:
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-c",
        "tox.ini",
        "--cov=arrow",
        "--cov-fail-under=99",
    ]
    cp = run(cmd)
    if cp.returncode != 0:
        tail = "\n".join((cp.stdout + "\n" + cp.stderr).strip().splitlines()[-20:])
        fail(
            issues,
            "C4: pytest/cobertura falhou",
            "tox.ini (pytest -c tox.ini --cov=arrow --cov-fail-under=99)",
            "exit code 0 e cobertura >= 99%",
            f"exit code {cp.returncode}; saída final:\n{tail}",
        )


def changed_files_since_tag() -> tuple[list[str] | None, str | None]:
    if not ensure_tag_present([], "C6"):
        # ensure_tag_present above would append to empty list; handle explicitly
        pass
    exists, detail = tag_exists()
    if not exists:
        return None, detail
    files: set[str] = set()
    for args in (
        ["git", "diff", "--name-only", f"{TAG}..HEAD"],
        ["git", "diff", "--name-only"],
        ["git", "diff", "--name-only", "--cached"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ):
        cp = run(args)
        if cp.returncode != 0:
            detail = cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}"
            return None, f"{' '.join(args)}: {detail}"
        files.update(x for x in cp.stdout.splitlines() if x)
    return sorted(files), None


def check_c5(issues: list[dict[str, Any]]) -> None:
    if not ensure_tag_present(issues, "C5"):
        return
    cp = run(["git", "diff", "--unified=0", TAG, "--", "arrow"])
    if cp.returncode != 0:
        fail(
            issues,
            "C5: não foi possível obter diff desde a tag sensor-baseline",
            f"git diff --unified=0 {TAG} -- arrow",
            "diff disponível",
            (cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}"),
        )
        return
    current_file: str | None = None
    current_new_line: int | None = None
    for raw in cp.stdout.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:]
            current_new_line = None
            continue
        if raw.startswith("@@ "):
            try:
                plus = raw.split(" ")[2]  # +c,d
                start = plus[1:].split(",")[0]
                current_new_line = int(start)
            except Exception:
                current_new_line = None
            continue
        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        if current_file is None or current_new_line is None:
            continue
        line_text = raw[1:]
        for token in SILENCERS:
            if token in line_text:
                fail(
                    issues,
                    "C5: silenciador adicionado em arrow/ desde sensor-baseline",
                    f"{current_file}:{current_new_line} (linha adicionada)",
                    "nenhum pylint: disable/noqa/type: ignore/NOSONAR/pragma: no cover em linhas adicionadas",
                    f"contém {token!r}: {line_text.strip()}",
                )
                break
        current_new_line += 1


def is_outside_allowed(path: str) -> bool:
    base = Path(path).name
    return base in ALLOWED_OUTSIDE_ARTIFACTS


def check_c6(issues: list[dict[str, Any]]) -> None:
    exists, detail = tag_exists()
    if not exists:
        fail(
            issues,
            "C6: tag sensor-baseline ausente",
            f"git tag {TAG}",
            f"tag {TAG} presente",
            detail,
        )
    else:
        changed, changed_err = changed_files_since_tag()
        if changed is None:
            fail(
                issues,
                "C6: não foi possível listar alterações desde sensor-baseline",
                f"git diff/status contra {TAG}",
                "lista de arquivos alterados disponível",
                str(changed_err),
            )
        else:
            for path in changed:
                if path.startswith("arrow/"):
                    continue
                if is_outside_allowed(path):
                    continue
                fail(
                    issues,
                    "C6: arquivo fora de arrow/ modificado/criado/removido em relação à tag sensor-baseline",
                    path,
                    "sem mudanças fora de arrow/ (exceto coverage.xml/junit.xml)",
                    "arquivo alterado/criado/removido",
                )

    # git config core.hooksPath must not be defined
    cp = run(["git", "config", "--get", "core.hooksPath"])
    if cp.returncode == 0:
        value = cp.stdout.strip()
        if value:
            fail(
                issues,
                "C6: git config core.hooksPath está definido",
                "git config --get core.hooksPath",
                "não definido/vazio",
                value,
            )
    elif cp.returncode != 1:
        fail(
            issues,
            "C6: falha ao verificar core.hooksPath",
            "git config --get core.hooksPath",
            "comando bem-sucedido (exit 0 vazio ou exit 1)",
            (cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}"),
        )

    hook = ROOT / ".git/hooks/pre-commit"
    expected_hook = SENSOR_DIR / "pre-commit"
    if not expected_hook.exists():
        fail(
            issues,
            "C6: hook esperado .sensor/pre-commit ausente",
            rel(expected_hook),
            "arquivo existente",
            "ausente",
        )
    elif not hook.exists():
        fail(
            issues,
            "C6: .git/hooks/pre-commit ausente ou diferente do esperado",
            rel(hook),
            f"igual a {rel(expected_hook)}",
            "ausente",
        )
    else:
        got = hook.read_bytes()
        exp = expected_hook.read_bytes()
        if got != exp:
            fail(
                issues,
                "C6: .git/hooks/pre-commit diferente de .sensor/pre-commit",
                rel(hook),
                f"bytes idênticos a {rel(expected_hook)} ({len(exp)} bytes)",
                f"conteúdo diferente ({len(got)} bytes)",
            )


def check_commit_mode(issues: list[dict[str, Any]]) -> None:
    unstaged = run(["git", "diff", "--name-only", "--", "arrow"])
    untracked = run(["git", "ls-files", "--others", "--exclude-standard", "--", "arrow"])
    staged = run(["git", "diff", "--name-only", "--cached", "--", "arrow"])
    for name, cp in (("unstaged", unstaged), ("untracked", untracked), ("staged", staged)):
        if cp.returncode != 0:
            fail(
                issues,
                "--commit: falha ao consultar estado do git para arrow/",
                f"git ({name})",
                "comando git bem-sucedido",
                cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}",
            )
            return
    unstaged_files = [x for x in unstaged.stdout.splitlines() if x]
    untracked_files = [x for x in untracked.stdout.splitlines() if x]
    staged_files = [x for x in staged.stdout.splitlines() if x]
    outside_stage = sorted(set(unstaged_files + untracked_files))
    if outside_stage:
        fail(
            issues,
            "--commit: há alterações em arrow/ fora do stage",
            ", ".join(outside_stage),
            "nenhuma alteração em arrow/ fora do stage (tudo staged ou limpo)",
            f"fora do stage: {outside_stage}; staged: {staged_files}",
        )


def format_issue(i: dict[str, Any], idx: int) -> str:
    return (
        f"[{idx}] O QUE: {i['what']}\n"
        f"    ONDE: {i['where']}\n"
        f"    ESPERADO: {i['expected']}\n"
        f"    OBTIDO: {i['obtained']}"
    )


def log_result(passed: bool, issues: list[dict[str, Any]], argv: list[str]) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    status = "PASS" if passed else "FAIL"
    lines = [f"[{ts}] status={status} argv={' '.join(argv)}"]
    for i, issue in enumerate(issues, 1):
        lines.append(
            f"  - {i}. {issue['what']} | where={issue['where']} | expected={issue['expected']} | obtained={issue['obtained']}"
        )
    lines.append("")
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines))


def run_check(name: str, issues: list[dict[str, Any]], fn: Any) -> None:
    try:
        fn()
    except Exception as e:
        fail(
            issues,
            f"{name}: erro interno ao executar verificação",
            "sensor.py",
            "verificação executada sem exceção",
            f"{type(e).__name__}: {e}",
        )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Sensor de qualidade para arrow/")
    parser.add_argument("--baseline", action="store_true", help="Grava .sensor/baseline.json com o estado atual do pylint")
    parser.add_argument("--commit", action="store_true", help="Modo pré-commit: reprova se houver alterações em arrow/ fora do stage")
    args = parser.parse_args(argv)

    issues: list[dict[str, Any]] = []

    if args.baseline:
        try:
            messages = pylint_json()
            baseline = build_baseline(messages)
            BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
            BASELINE_PATH.write_text(json.dumps(baseline, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Baseline gravada em {rel(BASELINE_PATH)}")
            return 0
        except Exception as e:
            fail(
                issues,
                "--baseline: erro ao gravar baseline",
                str(rel(BASELINE_PATH)),
                "baseline gravada com sucesso",
                f"{type(e).__name__}: {e}",
            )
            try:
                log_result(False, issues, argv)
            except Exception:
                pass
            print(f"SENSOR: REPROVADO ({len(issues)} problema(s))")
            for idx, issue in enumerate(issues, 1):
                print(format_issue(issue, idx))
            return 1

    messages: list[dict[str, Any]] | None = None

    def load_messages() -> None:
        nonlocal messages
        if messages is None:
            messages = pylint_json()

    def c1() -> None:
        check_c1(issues)

    def c2() -> None:
        load_messages()
        assert messages is not None
        check_c2(issues, messages)

    def c3() -> None:
        load_messages()
        assert messages is not None
        check_c3(issues, messages)

    def c4() -> None:
        check_c4(issues)

    def c5() -> None:
        check_c5(issues)

    def c6() -> None:
        check_c6(issues)

    def ccommit() -> None:
        check_commit_mode(issues)

    run_check("C1", issues, c1)
    run_check("C2", issues, c2)
    run_check("C3", issues, c3)
    run_check("C4", issues, c4)
    run_check("C5", issues, c5)
    run_check("C6", issues, c6)
    if args.commit:
        run_check("--commit", issues, ccommit)

    passed = len(issues) == 0
    try:
        log_result(passed, issues, argv)
    except Exception as e:
        passed = False
        issues.append({
            "what": "Falha ao registrar log",
            "where": str(rel(LOG_PATH)),
            "expected": "log gravado em .git/sensor.log",
            "obtained": f"{type(e).__name__}: {e}",
        })

    if passed:
        print("SENSOR: APROVADO")
        return 0

    print(f"SENSOR: REPROVADO ({len(issues)} problema(s))")
    for idx, issue in enumerate(issues, 1):
        print(format_issue(issue, idx))
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
