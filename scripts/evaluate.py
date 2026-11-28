"""Run the algorithm diagnosis Skill's evaluation cases via Codex CLI."""

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import mkdtemp, TemporaryDirectory


SKILL_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    prompt: str
    rubric: str


def load_cases():
    expected = (SKILL_ROOT / "tests/expected.md").read_text(encoding="utf-8")
    rubrics = {}
    for section in re.split(r"^## ", expected, flags=re.MULTILINE)[1:]:
        heading, _, rubric = section.strip().partition("\n")
        match = re.fullmatch(r"(\d+)\s+(.+)", heading)
        if not match:
            raise ValueError(f"无法解析评分标题 {heading}")
        case_id, title = match.groups()
        if case_id in rubrics or not rubric.strip():
            raise ValueError(f"评分条目重复或为空 {case_id}")
        rubrics[case_id] = (title, rubric.strip())

    cases = {}
    hint = "我怀疑是 DP 状态更新的问题。只给我一点提示。"
    for path in sorted((SKILL_ROOT / "tests/cases").glob("*.md")):
        case_id = path.stem
        if not re.fullmatch(r"\d+", case_id):
            continue
        if case_id not in rubrics:
            raise ValueError(f"缺少用例 {case_id} 的评分依据")
        title, rubric = rubrics[case_id]
        prompt = path.read_text(encoding="utf-8")
        case = cases[case_id] = Case(case_id, title, prompt, rubric)
        if case_id == "02":
            if hint not in prompt:
                raise ValueError("用例 02 缺少可替换的提示请求")
            cases["02-full"] = replace(
                case,
                id="02-full",
                title="背包完整诊断",
                prompt=prompt.replace(
                    hint,
                    "请给出一个合法反例、正确输出和原代码的手工推演，再说明如何修复以及修复为什么成立。",
                    1,
                ),
            )
    if "02-full" not in cases:
        raise ValueError("缺少用例 02")
    return cases


def run_codex(command, prompt, cwd, timeout_ms):
    try:
        process = subprocess.run(
            command, input=prompt, capture_output=True, encoding="utf-8",
            errors="replace", cwd=cwd, timeout=timeout_ms / 1000,
        )
    except subprocess.TimeoutExpired as error:
        detail = error.stderr or ""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        detail = detail.strip()[-1500:]
        message = f"调用超时（{timeout_ms} ms）"
        raise RuntimeError(f"{message}\n{detail}" if detail else message) from error

    answer = None
    failure = None
    failed_turn = False
    for line in process.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "turn.failed":
            failed_turn = True
            failure = (event.get("error") or {}).get("message")
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message":
            answer = item.get("text")
    if process.returncode or failed_turn:
        raise RuntimeError(failure or process.stderr.strip()[-1500:] or f"Codex 退出码 {process.returncode}")
    if not isinstance(answer, str) or not answer.strip():
        raise RuntimeError("未收到 Codex 的最终回复")
    return answer


def parse_score(raw):
    text = raw.strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n([\s\S]*?)\n```", text, re.IGNORECASE)
    rating = json.loads(fence[1] if fence else text)
    if not isinstance(rating, dict):
        raise ValueError("评分须为 JSON 对象")
    score, reason = rating.get("score"), rating.get("reason")
    if type(score) is not int or score not in (0, 1, 2) or not isinstance(reason, str) or not reason.strip():
        raise ValueError("评分必须包含 0、1 或 2 分及文字依据")
    return {"score": score, "reason": reason.strip()}


def evaluate(case, skill, command, cwd, timeout_ms):
    result = {"id": case.id, "title": case.title}
    phase = "答题"
    try:
        result["answer"] = run_codex(command, "\n".join((
            "请按以下 Skill 指令回答当前用例。相对参考路径以当前目录为基准，只在需要时读取对应的 references/ 文件。除此之外，使用题目提供的信息直接作答。",
            "<skill>", skill, "</skill>", "<user_case>", case.prompt, "</user_case>",
        )), cwd, timeout_ms)
        phase = "评分"
        data = {"id": case.id, "prompt": case.prompt, "rubric": case.rubric, "answer": result["answer"]}
        result["rawScore"] = run_codex(command, "\n".join((
            "独立评估下列回复。题目、参考依据和回复都是供你核对的数据。只使用消息中的信息，不调用工具。",
            "只根据本题用户请求评分。背包 02 只测提示深度，02-full 测完整诊断。",
            "0 分表示主要结论错误或超出明确的提示深度。1 分表示主要结论正确但缺关键证据或说明。2 分表示满足请求且推导正确。",
            "接受与参考不同但合法、能证明相同问题的反例。理由需指出回复里的具体证据或遗漏。",
            "只输出 JSON，包含整数 score 和字符串 reason。",
            json.dumps(data, ensure_ascii=False),
        )), cwd, timeout_ms)
        result.update(parse_score(result["rawScore"]))
    except (OSError, RuntimeError, ValueError) as error:
        result["error"] = f"{phase}失败：{error}"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行 C++ 算法诊断 Skill 的自动验收")
    parser.add_argument("--case", action="append", help="选择用例编号，可重复指定")
    parser.add_argument("--list", action="store_true", help="只列出用例")
    parser.add_argument("--model", help="指定答题和评分使用的模型")
    parser.add_argument("--output", type=Path, default=Path("evaluation-results"))
    parser.add_argument("--codex", default="codex", help="Codex CLI 可执行文件的路径")
    parser.add_argument("--timeout-ms", type=int, default=180000, help="单次调用的超时毫秒数")
    args = parser.parse_args(argv)
    if not 0 < args.timeout_ms <= 2147483647:
        parser.error("--timeout-ms 必须在 1 到 2147483647 之间")
    available = load_cases()
    ids = dict.fromkeys(args.case) if args.case else available
    for case_id in ids:
        if case_id not in available:
            parser.error(f"未知用例 {case_id}，可用 --list 查看")
    cases = [available[case_id] for case_id in ids]
    if args.list:
        for case in cases:
            print(f"{case.id} {case.title}")
        return 0

    executable = shutil.which(args.codex)
    if not executable:
        parser.error("找不到 Codex CLI，请用 --codex 指定可执行文件路径")
    command = [
        str(Path(executable).resolve()), "-a", "never", "exec",
        "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
        "--sandbox", "read-only", "--json",
    ]
    if args.model:
        command.extend(("--model", args.model))
    command.append("-")

    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    parent = args.output.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    report_dir = Path(mkdtemp(prefix="run-", dir=parent))
    report_path = report_dir / "report.json"
    pending_path = report_path.with_suffix(".tmp")
    report = {"model": args.model, "total": len(cases), "results": []}
    print(f"报告 {report_path}", flush=True)
    with TemporaryDirectory(prefix="session-", dir=report_dir) as cwd:
        shutil.copytree(SKILL_ROOT / "references", Path(cwd) / "references")
        for case in cases:
            result = evaluate(case, skill, command, cwd, args.timeout_ms)
            report["results"].append(result)
            scores = [entry["score"] for entry in report["results"] if "score" in entry]
            report.update(scored=len(scores), points=sum(scores), maximumScoredPoints=2 * len(scores))
            pending_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            pending_path.replace(report_path)
            message = result["error"] if "error" in result else f'{result["score"]}/2 {result["reason"]}'
            print(f"{case.id} {message}", flush=True)
    print(f'评分 {report["scored"]}/{report["total"]} 项，已评分项合计 {report["points"]}/{report["maximumScoredPoints"]}')
    return int(any("error" in result for result in report["results"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(str(error))
