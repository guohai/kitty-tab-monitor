"""Pause detection + cheap heuristics for 'this tab is awaiting a decision'.

The heuristic is a pre-filter that keeps us from calling the LLM on every
stable screen. The LLM makes the actual decision.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Iterable

# Selector glyphs seen in TUI menus (Claude Code, gum, fzf, inquirer, ...).
_SEL = r">\*❯›▶→➤"

_DECISION_PATTERNS = [
    re.compile(rf"(?im)^\s*[{_SEL}]\s*\(?\d+[\.\)]\s+\S"),           # "❯ 1. Yes", "* (3) Skip"
    re.compile(r"(?i)\b(y\s*/\s*n|n\s*/\s*y|yes\s*/\s*no)\b"),        # y/n, yes/no
    re.compile(r"(?i)\[\s*[yn]\s*/\s*[yn]\s*\]"),                     # [Y/n] [y/N]
    re.compile(r"(?:是\s*/\s*否|否\s*/\s*是|[\[【]\s*是\s*/\s*否\s*[\]】])"),
    re.compile(r"(?i)\b(?:s[ií]\s*/\s*no|no\s*/\s*s[ií])\b"),
    re.compile(r"(?i)\b(do you want to|would you like to|are you sure|"
               r"select an option|choose one|"
               r"pick an option|which one)\b"),
    re.compile(
        rf"(?im)^\s*[{_SEL}]?\s*"
        r"(?:proceed|continue|overwrite|replace|confirm)\s*[?:]?\s*$"
    ),
    re.compile(
        rf"(?m)^\s*[{_SEL}]?\s*"
        r"(?:继续|繼續|确认|確認|覆盖|覆蓋|替换|替換)\s*[?？:：]?\s*$"
    ),
    re.compile(
        rf"(?im)^\s*[{_SEL}]?\s*"
        r"(?:continuar|proceder|confirmar|sobrescribir|reemplazar)\s*[¿?:]?\s*$"
    ),
    re.compile(r"(?i)\?\s+(?:if\s+(?:yes|so)|otherwise)\b"),             # "Sound right? If yes, ..."
    re.compile(
        r"(?i)\bif\s+(?:this|that|it)\s+(?:all\s+)?"
        r"(?:looks|sounds|seems|feels)\s+(?:right|good|correct|reasonable)\b"
    ),                                                                    # "If it looks right, I'll ..."
    re.compile(r"(?:请选择|請選擇)(?:一个|一個)?(?:选项|選項)"),
    re.compile(r"(?:是否|要不要|你(?:是否)?(?:确定|確定)|您(?:是否)?(?:确定|確定))"),
    re.compile(
        r"(?:如果|若)(?:这|這|这个|這個|它).{0,16}"
        r"(?:没问题|沒問題|不错|不錯|正确|正確|合理)"
    ),
    re.compile(r"(?i)¿[^?\n]+\?"),
    re.compile(r"(?i)\b(?:seleccion[ae]|elij[ae])\s+(?:una?\s+)?opci[oó]n\b"),
    re.compile(r"(?i)\b(?:desea|quieres?|quiere)\s+(?:continuar|proceder)\b"),
    re.compile(
        r"(?i)\bsi\s+(?:esto|eso|todo)\s+(?:te\s+)?"
        r"(?:parece|suena|se\s+ve)\s+(?:bien|correct[oa]|razonable)\b"
    ),
    re.compile(r"(?i)press\s+(enter|return|any key)\b"),
    re.compile(r"(?:按|按下)(?:回车|回車|返回|任意键|任意鍵)"),
    re.compile(r"(?i)presion[ae]\s+(?:intro|enter|retorno|cualquier tecla)\b"),
    re.compile(
        r"(?i)\b(?:souhaitez-vous|voulez-vous|êtes-vous\s+s[uû]r|"
        r"m[oö]chten\s+sie|sind\s+sie\s+sicher|deseja|tem\s+certeza)\b"
    ),
    re.compile(
        rf"(?im)^\s*[{_SEL}]?\s*(?:continuer|confirmer|fortfahren|"
        r"bestätigen|weiter|sim)\s*[?:]?\s*$"
    ),
    re.compile(r"(?:続行しますか|よろしいですか|選択してください|続けますか)"),
    re.compile(rf"(?m)^\s*[{_SEL}]?\s*(?:続行|続ける|確認|はい)\s*[?？:]?\s*$"),
    re.compile(r"(?:계속하시겠습니까|확실합니까|선택하세요|선택하십시오)"),
    re.compile(rf"(?m)^\s*[{_SEL}]?\s*(?:계속|확인|예|네)\s*[?？:]?\s*$"),
]

_PASSWORD_PATTERNS = [
    re.compile(
        r"(?i)(password|passphrase|pin|otp|2fa|verification code|pairing code|"
        r"secret|token)\s*[:?]\s*$"
    ),
    re.compile(r"(?i)\benter\b.*\b(password|passphrase|pin|pairing code)\b"),
    re.compile(r"(?:密码|密碼|口令|验证码|驗證碼|动态码|動態碼)\s*[:：?？]\s*$"),
    re.compile(r"(?:请输入|請輸入|输入|輸入).*(?:密码|密碼|口令|验证码|驗證碼)"),
    re.compile(
        r"(?i)(?:contrase(?:ñ|n)a|c[oó]digo\s+(?:de\s+)?verificaci[oó]n|"
        r"c[oó]digo\s+pin)\s*[:¿?]?\s*$"
    ),
    re.compile(
        r"(?i)(?:introduzca|ingrese|escriba).*(?:contrase(?:ñ|n)a|c[oó]digo\s+pin)"
    ),
    re.compile(r"(?i)(?:mot\s+de\s+passe|passwort|senha)\s*[:?]?\s*$"),
    re.compile(r"(?:パスワード|暗証番号)\s*[:：?？]?\s*$"),
    re.compile(r"(?:비밀번호|암호)\s*[:：?？]?\s*$"),
]

_AUTO_MODE_FAILURE = re.compile(
    r"(?is)(?:"
    r"auto mode cannot determine the safety"
    r"|(?:agent|bash|tool(?: use)?)\s+denied by auto mode.{0,200}?"
    r"(?:classifier|model).{0,40}?"
    r"(?:unavailable|overloaded|rate[- ]limited|failed|error)"
    r")"
)

_TRANSIENT_AGENT_MODEL_FAILURES = (
    re.compile(
        r"(?im)^[^\S\r\n]*(?:[●■⚠]\s*)?"
        r"(?:(?:api\s+)?error\s*:\s*)?"
        r"(?:the\s+)?selected\s+model\s+is\s+(?:currently\s+)?at\s+capacity\b"
    ),
    re.compile(
        r"(?is)(?:^|\n)\s*(?:[●■⚠]\s*)?"
        r"exceeded\s+retry\s+limit\b.{0,180}?"
        r"(?:last\s+)?status\s*:\s*429\s+too\s+many\s+requests\b"
    ),
    re.compile(
        r"(?is)(?:^|\n)\s*(?:[●■]\s*)?"
        r"(?:api\s+error|error|unexpected\s+status)\s*:?\s*"
        r"(?:429|5\d\d)\b.{0,1000}?"
        r"(?:no\s+available.{0,100}?accounts?.{0,100}?requested\s+model|"
        r"(?:requested\s+)?model.{0,120}?"
        r"(?:temporarily\s+unavailable|overloaded|at\s+capacity|"
        r"capacity\s+exhausted|rate[- ]limited)|"
        r"server[- ]side\s+issue.{0,120}?(?:temporary|try\s+again))"
    ),
    re.compile(
        r"(?is)(?:^|\n)\s*(?:[●■]\s*)?(?:api\s+)?error\b.{0,300}?"
        r"(?:model|inference\s+(?:service|gateway)).{0,160}?"
        r"(?:temporarily\s+unavailable|overloaded|at\s+capacity).{0,300}?"
        r"(?:try\s+again|retry)"
    ),
)

_CLASSIFIER_BLOCKED_PATTERNS = (
    re.compile(
        r"(?is)\bclassifier\b.{0,200}?\b(?:block(?:s|ed|ing)?|"
        r"unavailable|rate[- ]limit(?:ed|ing)?|cannot determine)\b"
    ),
    re.compile(
        r"(?:分类器|分類器).{0,80}(?:阻止|阻擋|阻塞|不可用|限流|速率限制)"
    ),
    re.compile(
        r"(?is)\bclasificador\b.{0,200}?\b(?:bloquea(?:do|ndo)?|"
        r"no\s+est[aá]\s+disponible|limitad[oa])\b"
    ),
)
_RETRY_OFFER_PATTERNS = (
    re.compile(
        r"(?is)\b(?:say|type|enter|send|reply(?:\s+with)?)\s+"
        r"[\"'`“”‘’]?retry\b"
    ),
    re.compile(
        r"(?is)\bor\s+(?:another|one\s+more)\s+[\"'`“”‘’]?retry\b"
    ),
    re.compile(
        r"(?:说|說|输入|輸入|回复|回覆|键入|鍵入).{0,12}(?:重试|重試)"
    ),
    re.compile(
        r"(?:再|再次|另一次).{0,8}(?:重试|重試)(?:即可|就好|吧|可以)"
    ),
    re.compile(
        r"(?is)\b(?:di|diga|escribe|escriba|responde|responda)\s+"
        r"[\"'`“”‘’]?(?:reintentar|reintenta|reintente)\b"
    ),
    re.compile(r"(?is)\b(?:o|u)\s+(?:otro|un\s+nuevo)\s+reintento\b"),
)

_PAGER_FOOTER = re.compile(
    r"(?im)^\s*(?:\(END\)|--\s*more\s*--|\(q\s+to\s+quit\))\s*$"
)

# Match tmux status prefixes without depending on session or window names.
# Some configurations omit the closing bracket and join the first window to
# the session with an underscore, for example `[session_0:shell* 1:agent-`.
_TMUX_STATUS_LINE = re.compile(
    r"^\[(?:"
    r"[^\]\r\n]+\]\s*(?:<[^\r\n]*?)?\d+:\S"            # [session] 0:shell, or [session]<… 3:shell* when narrow
    r"|[^\]\r\n]+_\d+:\S+(?:\s+\d+:\S+)+"          # [session_0:shell 1:agent
    r")"
)

# Claude keeps these counters moving while a subagent approval menu is waiting.
# Normalize only elapsed values followed by its activity separator so ordinary
# command output containing durations still participates in stability checks.
_CLAUDE_ACTIVITY_ELAPSED = re.compile(
    r"(?<![\w.])(?:"
    r"\d+\s*h(?:\s*\d+\s*m)?(?:\s*\d+\s*s)?|"
    r"\d+\s*m(?:\s*\d+\s*s)?|"
    r"\d+\s*s"
    r")(?=\s*·)"
)
_CLAUDE_ACTIVITY_TOKENS = re.compile(
    r"(?P<marker>·\s*[↓↑]\s*)\d+(?:\.\d+)?[kKmM]?\s+tokens\b"
)
_CLAUDE_COMMAND_STATUS_GLYPH = re.compile(
    r"^\s*[●◐◓◑◒✢✽✻✶✳*]\s+(?=Running\s+\d+\s+shell\s+commands?\b)",
    re.I,
)
_SELECTED_NUMBERED_OPTION = re.compile(
    rf"(?i)^\s*[{_SEL}]\s*\(?\d+[\.\)]\s+\S"
)
_AGENT_DECISION_HEADER = re.compile(
    r"^\s*(?:Bash command|Shell command|Tool use|Monitor)\b",
    re.I,
)
_AGENT_COMMAND_BODY_LINE = re.compile(r"^\s*│")
_DOLLAR_COMMAND_BODY_LINE = re.compile(r"^\s*\$\s+\S")
_GENERIC_TOOL_HEADER = re.compile(r"^[^\W\d_][\w -]{0,47}$", re.UNICODE)
_AGENT_COMMAND_GAP_BOUNDARY = re.compile(r"^\s*[●⏺✻⎿❯›]")
_AGENT_DECISION_QUESTION = re.compile(
    r"\b(?:do you want to proceed|would you like to run the following command|"
    r"select an option|choose one|pick an option)\b",
    re.I,
)
_AGENT_DECISION_CONTROLS = re.compile(
    r"\bEsc to cancel\b|\bTab to amend\b|\bctrl\+e to explain\b",
    re.I,
)
_AGENT_INPUT_LINE = re.compile(
    r"^\s*[❯›▶→➤]\s*(?P<value>.*)$"
)
_LETTERED_OPTION_LINE = re.compile(
    r"(?i)^\s*(?:[-*•]\s*)?(?:(?P<plain>[A-H])[.)]|\((?P<paren>[A-H])\))\s+\S"
)
_PREFIXED_NUMBERED_OPTION_LINE = re.compile(
    r"(?i)^\s*(?P<prefix>[^\W\d_][\w-]*"
    r"(?:[ \t]+[^\W\d_][\w-]*){0,2})[ \t]+"
    r"(?P<number>[1-9])\s*(?:[-—:.)]|$)"
)
_CHOICE_BLOCK_FRAMING = re.compile(
    r"(?i)(?:"
    r"\b(?:next\s+)?question\b|"
    r"\b(?:approach|choose|choice|decision|select|option|preference)s?\b|"
    r"\brecommend(?:ed|ation)?\b|\bgo\s+with\b|\bmy\s+lean\b|"
    r"(?:问题|問題|选择|選擇|建议|建議|倾向|傾向|推荐|推薦)|"
    r"\b(?:pregunta|opci[oó]n|elegir|recomiendo|prefiero)\b|"
    r"\b(?:question|choix|option|recommande|préfère)\b|"
    r"\b(?:frage|auswahl|option|empfehle|bevorzuge)\b|"
    r"\b(?:pergunta|escolha|op[cç][aã]o|recomendo|prefiro)\b|"
    r"(?:質問|選択|おすすめ|推奨)|(?:질문|선택|추천)"
    r")"
)
_AGENT_OUTPUT_BOUNDARY = re.compile(
    r"(?i)^\s*(?:"
    r"[✻✽✢✶✳*].*\b(?:done|finished|completed)\b|"
    r"\d+\s+tasks?\s*\(|"
    r"[❯›▶→➤]\s*$|"
    r"(?:auto|manual|plan)\s+mode\s+on\b"
    r")"
)
_AGENT_COMPLETION_LINE = re.compile(
    r"(?i)^\s*[✻✽✢✶✳].*\b(?:done|finished|completed)\b"
)
_SHELL_READY_PROMPT = re.compile(
    r"(?i)^\s*(?:"
    r"[$%](?:\s+.*)?|#|"
    r"(?:[\w.-]+@[\w.-]+|(?:ba|z|fi)?sh(?:-\S+)?)"
    r"[^\r\n]{0,160}[$%#](?:\s+.*)?"
    r")\s*$"
)
_QUESTION_PUNCTUATION = re.compile(r"[?？؟՞፧]")
_AGENT_UI_LINE = re.compile(
    r"(?i)(?:"
    r"\b(?:auto|manual|plan|accept edits) mode on\b|"
    r"^\s*[◼◻✔]\s"
    r")"
)


def _structural_command_header(lines: list[str], before: int):
    """Find a complete adjacent pipe-body block under an unfamiliar tool title."""
    body_lines = [
        index
        for index in range(before)
        if _AGENT_COMMAND_BODY_LINE.match(lines[index])
    ]
    if not body_lines:
        return None

    groups = []
    group = [body_lines[0]]
    for index in body_lines[1:]:
        if index == group[-1] + 1:
            group.append(index)
        else:
            groups.append((group[0], group[-1]))
            group = [index]
    groups.append((group[0], group[-1]))

    known_headers = [
        index
        for index in range(before)
        if _AGENT_DECISION_HEADER.match(lines[index])
    ]
    for known in reversed(known_headers):
        for first, last in groups:
            if first <= known:
                continue
            header_gap = [
                line for line in lines[known + 1:first] if line.strip()
            ]
            menu_gap = [
                line for line in lines[last + 1:before] if line.strip()
            ]
            if (len(header_gap) <= 6 and len(menu_gap) <= 6
                    and not any(_AGENT_COMMAND_GAP_BOUNDARY.match(line)
                                for line in header_gap + menu_gap)):
                return known

    # An unfamiliar header can only introduce the first visible pipe block.
    # Later blocks may be approval-gate explanations that also use a pipe.
    for first, last in groups[:1]:
        menu_gap = [line for line in lines[last + 1:before] if line.strip()]
        if len(menu_gap) > 6 or any(
            _AGENT_COMMAND_GAP_BOUNDARY.match(line) for line in menu_gap
        ):
            continue
        header = first - 1
        while header >= 0 and not lines[header].strip():
            header -= 1
        if header < 0:
            continue
        title = lines[header].strip()
        if _GENERIC_TOOL_HEADER.fullmatch(title):
            return header
    return None


def _structural_command_tail(lines: list[str], before: int):
    """Find an adjacent visible command tail whose header scrolled out of the TUI."""
    body_lines = [
        index
        for index in range(before)
        if _AGENT_COMMAND_BODY_LINE.match(lines[index])
    ]
    if not body_lines:
        return None

    groups = []
    group = [body_lines[0]]
    for index in body_lines[1:]:
        if index == group[-1] + 1:
            group.append(index)
        else:
            groups.append((group[0], group[-1]))
            group = [index]
    groups.append((group[0], group[-1]))

    # Prefer the earliest adjacent group. A later pipe block can be the gate's
    # diagnostic rather than command text (for example "Contains ...").
    for first, last in groups:
        menu_gap = [line for line in lines[last + 1:before] if line.strip()]
        if len(menu_gap) > 6:
            continue
        if any(
            _AGENT_COMMAND_GAP_BOUNDARY.match(line)
            or _AGENT_OUTPUT_BOUNDARY.match(line)
            for line in menu_gap
        ):
            continue
        return first, last
    return None


def _tail(text: str, n: int) -> str:
    lines = [ln.rstrip() for ln in text.splitlines()]
    while lines and not lines[-1].strip():   # drop the blank area below a prompt
        lines.pop()
    return "\n".join(lines[-n:])


def _stable_tail(text: str, n: int) -> str:
    """Remove volatile terminal UI details before hashing terminal content."""
    lines = [line.rstrip() for line in text.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and _TMUX_STATUS_LINE.match(lines[-1]):
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    normalized = []
    for line in lines[-n:]:
        line = _CLAUDE_COMMAND_STATUS_GLYPH.sub("", line)
        line = _CLAUDE_ACTIVITY_ELAPSED.sub("<elapsed>", line)
        line = _CLAUDE_ACTIVITY_TOKENS.sub(r"\g<marker><tokens>", line)
        normalized.append(line)
    return "\n".join(normalized)


def signature(text: str, n: int) -> str:
    return hashlib.sha1(_stable_tail(text, n).encode()).hexdigest()


def _final_paragraph_has_question(text: str) -> bool:
    semantic_lines = [
        line for line in text.splitlines()
        if not _AGENT_UI_LINE.search(line)
        and not _AGENT_COMPLETION_LINE.search(line)
        and not re.match(r"^\s*[❯›▶→➤]\s*$", line)
        and not re.match(r"^\s*[─━-]{8,}\s*$", line)
    ]
    paragraphs = re.split(r"\n\s*\n", "\n".join(semantic_lines).strip())
    return bool(paragraphs and _QUESTION_PUNCTUATION.search(paragraphs[-1]))


def _sequential_choice_bounds(
    lines: list[str], options: list[tuple[int, int, str]]
):
    runs = []
    run = []
    for option in options:
        if (run
                and option[1] == run[-1][1] + 1
                and option[2] == run[-1][2]
                and option[0] - run[-1][0] <= 12):
            run.append(option)
        else:
            if len(run) >= 2:
                runs.append(run)
            run = [option]
    if len(run) >= 2:
        runs.append(run)

    for run in reversed(runs):
        first, last = run[0][0], run[-1][0]
        start = first
        cursor = first - 1
        while cursor >= 0 and not lines[cursor].strip():
            cursor -= 1
        while cursor >= 0 and lines[cursor].strip():
            start = cursor
            cursor -= 1

        end = len(lines)
        for index in range(last + 1, len(lines)):
            if _AGENT_OUTPUT_BOUNDARY.search(lines[index]):
                end = index
                break

        context = "\n".join(lines[start:end])
        if (len(run) >= 3
                or _CHOICE_BLOCK_FRAMING.search(context)
                or _final_paragraph_has_question(context)):
            return start, end
    return None


def _lettered_choice_bounds(lines: list[str], after: int = -1):
    options = []
    for index, line in enumerate(lines):
        if index <= after:
            continue
        match = _LETTERED_OPTION_LINE.match(line)
        if match:
            label = (match.group("plain") or match.group("paren")).upper()
            options.append((index, ord(label), "lettered"))
    return _sequential_choice_bounds(lines, options)


def _prefixed_numbered_choice_bounds(lines: list[str], after: int = -1):
    options = []
    for index, line in enumerate(lines):
        if index <= after:
            continue
        match = _PREFIXED_NUMBERED_OPTION_LINE.match(line)
        if match:
            prefix = " ".join(match.group("prefix").casefold().split())
            options.append((index, int(match.group("number")), prefix))
    return _sequential_choice_bounds(lines, options)


def _completed_turn_bounds(lines: list[str]):
    completions = [
        index for index, line in enumerate(lines)
        if _AGENT_COMPLETION_LINE.search(line)
    ]
    if not completions:
        return None

    end = completions[-1]
    shell_prompts = [
        index for index, line in enumerate(lines)
        if _SHELL_READY_PROMPT.match(line)
    ]
    if shell_prompts and shell_prompts[-1] > end:
        return None

    prior_inputs = [
        index for index, line in enumerate(lines[:end])
        if (match := _AGENT_INPUT_LINE.match(line))
        and match.group("value").strip()
        and not _SELECTED_NUMBERED_OPTION.search(line)
    ]
    prior_completions = completions[:-1]
    start = max(
        prior_inputs[-1] + 1 if prior_inputs else 0,
        prior_completions[-1] + 1 if prior_completions else 0,
    )
    while start < end and not lines[start].strip():
        start += 1
    return start, end


def interaction_surface(text: str, n: int = 40) -> str:
    """Return the newest interactive region, excluding older transcript UI."""
    stable = _stable_tail(text, n)
    lines = stable.splitlines()
    input_lines = [
        (index, match.group("value").strip())
        for index, line in enumerate(lines)
        if (match := _AGENT_INPUT_LINE.match(line))
        and not _SELECTED_NUMBERED_OPTION.search(line)
    ]
    last_empty_input = max(
        (index for index, value in input_lines if not value),
        default=-1,
    )
    last_shell_prompt = max(
        (index for index, line in enumerate(lines) if _SHELL_READY_PROMPT.match(line)),
        default=-1,
    )
    last_nonempty_input = max(
        (index for index, value in input_lines if value),
        default=-1,
    )
    last_agent_input = max(
        (index for index, _value in input_lines),
        default=-1,
    )
    last_completion = max(
        (index for index, line in enumerate(lines)
         if _AGENT_COMPLETION_LINE.search(line)),
        default=-1,
    )
    ready_barrier = max(last_empty_input, last_shell_prompt)
    selected = [
        index for index, line in enumerate(lines)
        if _SELECTED_NUMBERED_OPTION.search(line)
        and index > ready_barrier
    ]
    if selected:
        selected_index = selected[-1]
        headers = [
            index for index, line in enumerate(lines[:selected_index + 1])
            if _AGENT_DECISION_HEADER.search(line)
        ]
        if headers:
            start = headers[-1]
        else:
            questions = [
                index for index, line in enumerate(lines[:selected_index + 1])
                if _AGENT_DECISION_QUESTION.search(line)
            ]
            question = questions[-1] if questions else selected_index
            has_following_dollar_command = any(
                _DOLLAR_COMMAND_BODY_LINE.match(line)
                for line in lines[question + 1:selected_index]
            )
            structural_header = (
                None
                if has_following_dollar_command
                else _structural_command_header(lines, question)
            )
            if has_following_dollar_command:
                start = question
            elif structural_header is not None:
                start = structural_header
            else:
                command_tail = _structural_command_tail(lines, question)
                start = (
                    command_tail[0]
                    if command_tail is not None
                    else question if questions else max(0, selected_index - 4)
                )

        end = len(lines)
        for index in range(selected_index + 1, len(lines)):
            if _AGENT_DECISION_CONTROLS.search(lines[index]):
                end = index + 1
                break
        return "\n".join(lines[start:end])

    if (last_agent_input == last_nonempty_input
            and last_nonempty_input > max(last_completion, last_shell_prompt)):
        return lines[last_nonempty_input]

    completed_bounds = _completed_turn_bounds(lines)
    if completed_bounds:
        start, end = completed_bounds
        turn_lines = lines[start:end]
        choice_bounds = _lettered_choice_bounds(turn_lines)
        if choice_bounds:
            choice_start, choice_end = choice_bounds
            return "\n".join(turn_lines[choice_start:choice_end]).rstrip()
        choice_bounds = _prefixed_numbered_choice_bounds(turn_lines)
        if choice_bounds:
            choice_start, choice_end = choice_bounds
            return "\n".join(turn_lines[choice_start:choice_end]).rstrip()
        return "\n".join(turn_lines).rstrip()

    latest_prior_input = max(last_nonempty_input, last_shell_prompt)
    choice_bounds = _lettered_choice_bounds(lines, latest_prior_input)
    if choice_bounds:
        start, end = choice_bounds
        return "\n".join(lines[start:end]).rstrip()

    choice_bounds = _prefixed_numbered_choice_bounds(lines, latest_prior_input)
    if choice_bounds:
        start, end = choice_bounds
        return "\n".join(lines[start:end]).rstrip()

    if last_empty_input >= last_shell_prompt and last_empty_input >= 0:
        prior_inputs = [
            index for index, value in input_lines
            if index < last_empty_input and value
        ]
        if prior_inputs:
            return "\n".join(lines[prior_inputs[-1] + 1:last_empty_input + 1])
    if last_shell_prompt >= 0:
        return "\n".join(lines[last_shell_prompt:])
    return stable


def decision_signature(text: str, n: int) -> str:
    """Hash the active interaction independently from surrounding output."""
    return hashlib.sha1(interaction_surface(text, n).encode()).hexdigest()


def _matches_extra(patterns: Iterable[re.Pattern], text: str) -> bool:
    return any(pattern.search(text) for pattern in (patterns or ()))


def looks_like_decision(
    text: str,
    n: int = 15,
    extra_patterns: Iterable[re.Pattern] = (),
):
    tail = interaction_surface(text, n)
    if not tail.strip():
        return False, None
    if _PAGER_FOOTER.search(tail):
        return False, None
    if _lettered_choice_bounds(tail.splitlines()):
        return True, "lettered choice block"
    if _prefixed_numbered_choice_bounds(tail.splitlines()):
        return True, "prefixed numbered choice block"
    if _final_paragraph_has_question(tail):
        return True, "final paragraph question"
    for pat in _DECISION_PATTERNS:
        if pat.search(tail):
            return True, pat.pattern[:30]
    if _matches_extra(extra_patterns, tail):
        return True, "configured pattern"
    return False, None


def looks_like_password(
    text: str,
    n: int = 6,
    extra_patterns: Iterable[re.Pattern] = (),
) -> bool:
    tail = interaction_surface(text, n)
    return (
        any(pattern.search(tail) for pattern in _PASSWORD_PATTERNS)
        or _matches_extra(extra_patterns, tail)
    )


def looks_like_pager(text: str, n: int = 8) -> bool:
    """Treat passive pager/diff views as content, never as decisions."""
    return bool(_PAGER_FOOTER.search(_stable_tail(text, n)))


def looks_like_auto_mode_failure(text: str, n: int = 20) -> bool:
    tail = _stable_tail(text, n)
    failures = list(_AUTO_MODE_FAILURE.finditer(tail))
    if not failures:
        return False

    # After switching to manual mode, the old error can remain above a fresh
    # approval menu. A newer decision supersedes that stale failure state.
    newer_text = tail[failures[-1].end():]
    return not any(pattern.search(newer_text) for pattern in _DECISION_PATTERNS)


def looks_like_transient_agent_model_failure(text: str, n: int = 40) -> bool:
    """Detect retryable model-capacity failures from any terminal agent."""
    surface = interaction_surface(text, n)
    return any(pattern.search(surface) for pattern in _TRANSIENT_AGENT_MODEL_FAILURES)


def looks_like_classifier_retry_offer(text: str, n: int = 40) -> bool:
    """Detect an agent asking the user to retry after classifier blockage."""
    tail = _stable_tail(text, n)
    blocked = any(pattern.search(tail) for pattern in _CLASSIFIER_BLOCKED_PATTERNS)
    offered = any(pattern.search(tail) for pattern in _RETRY_OFFER_PATTERNS)
    return blocked and offered


@dataclass
class WindowState:
    last_sig: str = ""
    stable_count: int = 0
    last_handled_sig: str = ""
    last_handled_decision_sig: str = ""
    last_action_ts: float = 0.0


class StabilityTracker:
    """Tracks how long each window's tail has stayed unchanged."""

    def __init__(self, stable_polls: int, capture_lines: int):
        self.stable_polls = stable_polls
        self.capture_lines = capture_lines
        self.states: dict[int, WindowState] = {}

    def update(self, window_id: int, text: str):
        st = self.states.setdefault(window_id, WindowState())
        sig = signature(text, self.capture_lines)
        if sig == st.last_sig:
            st.stable_count += 1
        else:
            st.last_sig = sig
            st.stable_count = 1
        return st, sig

    def is_paused(self, st: WindowState) -> bool:
        return st.stable_count >= self.stable_polls
