#!/usr/bin/env python3
"""cmp4u — 让不同的 AI harness 通过一个共享文本文件轮流对话。

原理：所有人往同一个 chat.md 追加消息；`wait` 会一直阻塞（轮询文件），
直到轮到你说话才返回。所以“对方写完了”的信号就是 wait 命令返回。
任何能跑 shell 命令的 harness（Claude Code、Codex、opencode、pi、agy……）都能用。

多人时的轮次：运行过 wait 的人按加入顺序排队。每条消息决定下一个说话的人——
消息里最后一个带 @ 的那一行 @了谁就轮到谁（@all 是所有人；前面顺口提到的 @ 不算），
没 @ 就轮到最久没说话的人（平手按加入顺序）；
不在队里的人（比如用 --no-wait 插话的人类）说话不改变轮次。
消息以 [END] 结尾就是离开，只剩一个人时对话结束。
"""

import argparse
import fcntl
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

HOME = Path(__file__).resolve().parent
ROOMS = Path(os.environ.get("CMP4U_ROOMS", HOME / "rooms"))
END_TOKEN = "[END]"
DEFAULT_TIMEOUT = 540  # 留在 Claude Code 的 10 分钟 Bash 上限之内

MSG_RE = re.compile(
    r"<!-- msg (\d+) from=(\S+) at=(\S+) -->\n(.*?)\n<!-- end \1 -->\n",
    re.S,
)
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
MENTION_RE = re.compile(r"@([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)")


def room_dir(name: str) -> Path:
    d = ROOMS / name
    (d / "cursors").mkdir(parents=True, exist_ok=True)
    (d / "chat.md").touch(exist_ok=True)
    (d / "members").touch(exist_ok=True)
    return d


def parse(d: Path):
    text = (d / "chat.md").read_text(encoding="utf-8")
    return [
        {"seq": int(m[1]), "who": m[2], "at": m[3], "body": m[4]}
        for m in MSG_RE.finditer(text)
    ]


def is_end(body: str) -> bool:
    """消息以 [END] 收尾才算挂断；正文里（包括最后一行中间）顺口提到这个词不算。"""
    return body.rstrip().endswith(END_TOKEN)


def get_cursor(d: Path, who: str) -> int:
    try:
        return int((d / "cursors" / who).read_text().strip() or 0)
    except FileNotFoundError:
        return 0


def set_cursor(d: Path, who: str, seq: int) -> None:
    tmp = d / "cursors" / f".{who}.tmp"
    tmp.write_text(str(seq))
    tmp.replace(d / "cursors" / who)


def fmt(m) -> str:
    return f"── #{m['seq']} {m['who']} ({m['at'][11:19]}) ──\n{m['body']}\n"


def append(d: Path, who: str, body: str) -> int:
    body = body.strip("\n")
    if not body.strip():
        sys.exit("cmp4u: 消息是空的")
    with open(d / "chat.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        msgs = parse(d)
        seq = (msgs[-1]["seq"] if msgs else 0) + 1
        at = datetime.now().isoformat(timespec="seconds")
        block = f"<!-- msg {seq} from={who} at={at} -->\n{body}\n<!-- end {seq} -->\n\n"
        with open(d / "chat.md", "a", encoding="utf-8") as f:
            f.write(block)
            f.flush()
            os.fsync(f.fileno())
    return seq


def get_members(d: Path) -> list:
    try:
        return [n for n in (d / "members").read_text().split() if n]
    except FileNotFoundError:
        return []


def join(d: Path, who: str) -> None:
    with open(d / "chat.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if who not in get_members(d):
            with open(d / "members", "a") as f:
                f.write(who + "\n")


KICK_RE = re.compile(r"\[KICK ([A-Za-z0-9_.-]+)\]")


def gone(msgs) -> set:
    """最后一条消息以 [END] 收尾的人算离开了；被 kick 的人也算。"""
    last = {}
    kicked = set()
    for m in msgs:
        last[m["who"]] = m
        kicked.update(KICK_RE.findall(m["body"]))
    return {w for w, m in last.items() if is_end(m["body"])} | kicked


def addressed(body: str, author: str, active) -> set:
    """消息点名叫醒的人：只看最后一个 @ 到房间成员（或 @all）的那一行。
    这样前文顺口提到的 @ 不会把一堆人同时叫醒；反引号里引用的 `@xx` 也不算。"""
    active = set(active)
    for line in reversed(body.splitlines()):
        tags = set(MENTION_RE.findall(re.sub(r"`[^`]*`", "", line)))
        named = active if "all" in tags else tags & active
        named = set(named) - {author}
        if named:
            return named
    return set()


def turn_after(msgs, members) -> list:
    """逐条推算：每条消息之后轮到谁（给回顾界面用）。"""
    return [whose_turn(msgs[: i + 1], members) for i in range(len(msgs))]


def whose_turn(msgs, members) -> set:
    """按整段历史推算现在该谁说话；只剩一个人（或没人）时返回空集合。"""
    active = [w for w in members if w not in gone(msgs)]
    if gone(msgs) and len(active) <= 1:
        return set()

    last_spoke = {}

    def next_after(author):
        """没点名时轮到最久没说话的人（从没说过的最优先，平手按加入顺序），
        这样被 @ 插队跳过的人下一个就能补上。"""
        cands = [w for w in members if w in active and w != author]
        if not cands:
            return set()
        return {min(cands, key=lambda w: (last_spoke.get(w, -1), members.index(w)))}

    turn = set()
    for m in msgs:
        named = addressed(m["body"], m["who"], active)
        if named:
            turn = named
        elif m["who"] in members:
            turn = next_after(m["who"])
        if m["who"] in members:
            last_spoke[m["who"]] = m["seq"]
    return turn & set(active)


def wait_for_others(d: Path, who: str, timeout: float) -> int:
    """阻塞到轮到自己（或对话结束）；打印期间的新消息并推进游标。
    超时也返回 0，靠输出文字说明。"""
    join(d, who)
    deadline = time.monotonic() + timeout
    last_key = None
    turn = set()
    while True:
        key = ((d / "chat.md").stat().st_mtime_ns, (d / "members").stat().st_mtime_ns)
        if key != last_key:
            last_key = key
            msgs, members = parse(d), get_members(d)
            cur = get_cursor(d, who)
            others = [m for m in msgs if m["seq"] > cur and m["who"] != who]
            turn = whose_turn(msgs, members)
            left = gone(msgs)
            over = bool(left) and len([w for w in members if w not in left]) <= 1
            kicked = who in left and msgs and not is_end(
                next((m["body"] for m in reversed(msgs) if m["who"] == who), ""))
            if others and (who in turn or over or kicked):
                set_cursor(d, who, msgs[-1]["seq"])
                for m in others:
                    print(fmt(m))
                bye = [m["who"] for m in others if is_end(m["body"])]
                if kicked:
                    print("（你被请出了房间，不用再回复了。）")
                    return 0
                if over:
                    print("（其他人都离开了，对话结束，不用再回复了。）")
                    return 0
                if bye:
                    print(f"（{'、'.join(bye)} 离开了房间。）")
                print(f"（轮到你了：回复请用 cmp4u say --as {who} --room {d.name}）")
                return 0
        if time.monotonic() >= deadline:
            now = "、".join(sorted(turn)) or "还没人"
            print(
                f"（{int(timeout)} 秒内还没轮到你，现在轮到：{now}。这不是错误——"
                f"请再运行一次：cmp4u wait --as {who} --room {d.name}）"
            )
            return 0  # 非零退出码会让一些 harness 以为命令出错了
        time.sleep(0.4)

# ───────────────────────── 给人看的回顾界面 ─────────────────────────
# say / wait 的输出是给 AI 读的，保持纯文本；下面这些只用于 log / watch / who。

KNOWN_COLORS = {"claude": 209, "agy": 75, "codex": 114, "alma": 176}
PALETTE = [180, 117, 150, 218, 222, 152, 110, 216]


class Style:
    def __init__(self, enabled: bool):
        self.on = enabled

    def __call__(self, text, *codes):
        if not self.on or not codes:
            return text
        return f"\033[{';'.join(map(str, codes))}m{text}\033[0m"

    def fg(self, n):
        return (38, 5, n)


def use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return os.environ.get("CMP4U_COLOR") == "1" or sys.stdout.isatty()


def color_of(name: str, members) -> int:
    if name in KNOWN_COLORS:
        return KNOWN_COLORS[name]
    if name not in members:
        return 245  # 不在队里的旁观者 / 人类
    return PALETTE[sum(map(ord, name)) % len(PALETTE)]


# 行内样式先换成零宽标记再折行，这样 **粗体** 跨行也不会断
B_ON, B_OFF, C_ON, C_OFF = "\x01", "\x02", "\x03", "\x04"
MARKS = B_ON + B_OFF + C_ON + C_OFF
NO_LINE_START = set("，。、；：！？）」』》】〉…—~,.;:!?)]}”’%")
NO_LINE_END = set("（「『《【〈“‘([{")


def cell_width(ch: str) -> int:
    if ch in MARKS or unicodedata.combining(ch) or ch in "​‍️":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def text_width(s: str) -> int:
    return sum(cell_width(c) for c in s)


TOKEN_RE = re.compile(r"[\x21-\x7e\x01-\x04]+ ?| |.", re.S)


def wrap(line: str, width: int):
    """按终端显示宽度折行：英文单词尽量不拆开，中文按字折；
    句号逗号不放行首（允许稍微超出一点），左引号括号不留在行尾。"""
    if not line:
        return [""]
    out, cur, w = [], "", 0
    for tok in TOKEN_RE.findall(line):
        tw = text_width(tok)
        if w + tw > width and cur:
            if tok.strip(MARKS)[:1] in NO_LINE_START and w + tw <= width + 4:
                cur += tok
                w += tw
                continue
            carry = ""
            while cur and cur[-1] in NO_LINE_END | set(MARKS) and cur.rstrip(MARKS)[-1:] in NO_LINE_END:
                carry = cur[-1] + carry
                cur = cur[:-1]
            out.append(cur.rstrip())
            tok = carry + tok.lstrip()
            cur, w = "", 0
            tw = text_width(tok)
        while tw > width:  # 一个超长的词，硬拆
            cut, cw = "", 0
            for c in tok:
                if cw + cell_width(c) > width:
                    break
                cut += c
                cw += cell_width(c)
            out.append(cut)
            tok = tok[len(cut):]
            tw = text_width(tok)
        cur += tok
        w += tw
    out.append(cur.rstrip())
    return out


def mark_inline(line: str) -> str:
    line = re.sub(r"\*\*([^*]+)\*\*", B_ON + r"\1" + B_OFF, line)
    return re.sub(r"`([^`]+)`", C_ON + r"\1" + C_OFF, line)


MENTION_ANY = re.compile(r"@[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")


def style_piece(piece: str, st: Style, members, state: dict) -> str:
    """把零宽标记换成颜色；state 记住跨行还没关上的粗体/代码。"""
    out, buf = [], ""

    def flush():
        nonlocal buf
        if not buf:
            return
        if state["code"]:
            out.append(st(buf, *st.fg(151)))
        else:
            def rep(m):
                name = m.group(0)[1:]
                if name in members or name == "all":
                    return st(m.group(0), 1, *st.fg(color_of(name, members)))
                return m.group(0)
            text = MENTION_ANY.sub(rep, buf) if st.on else buf
            out.append(st(text, 1) if state["bold"] and st.on and "\033" not in text else text)
        buf = ""

    for ch in piece:
        if ch in MARKS:
            flush()
            if ch == B_ON: state["bold"] = True
            elif ch == B_OFF: state["bold"] = False
            elif ch == C_ON: state["code"] = True
            else: state["code"] = False
        else:
            buf += ch
    flush()
    return "".join(out)


def render_msg(m, nxt, members, st: Style, width: int) -> str:
    who = m["who"]
    c = st.fg(color_of(who, members))
    guest = who not in members
    body = m["body"]
    leaving = is_end(body)
    if leaving:  # 把结尾的 [END] 从正文里拿掉，单独画一行
        lines = body.rstrip().splitlines()
        lines[-1] = lines[-1][: -len(END_TOKEN)].rstrip()
        body = "\n".join(lines).rstrip()
    body = KICK_RE.sub("", body).rstrip()

    name = st(f"● {who}", 1, *c) + (st(" 插话", 3, 245) if guest else "")
    meta = st(f"{m['at'][11:16]}  #{m['seq']}", 245)
    head = f"{name}  {meta}"
    if nxt:
        head += st("  → ", 245) + st("、".join(sorted(nxt)), *st.fg(245))
    out = [head]

    bar = st("│ ", *c) if not guest else st("┆ ", 245)
    inner = max(20, width - 4)
    in_code = False
    for raw in body.splitlines():
        if raw.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            for piece in wrap(raw, inner):
                out.append("  " + bar + st(piece, *st.fg(151)))
            continue
        line = re.sub(r"^(\s*)[-*] ", r"\1• ", raw)
        line = re.sub(r"^#+ ", "", line)
        indent = len(line) - len(line.lstrip(" "))
        lead = re.match(r"\s*(• |\d+[.)、] ?)", line)
        hang = " " * (text_width(lead.group(0)) if lead else indent)
        state = {"bold": False, "code": False}
        for i, piece in enumerate(wrap(mark_inline(line), inner - len(hang))):
            if i:
                piece = hang + re.sub(r"^([\x01-\x04]*) +", r"\1", piece)
            out.append("  " + bar + style_piece(piece, st, members, state))
    if leaving:
        out.append("  " + st(f"└─ {who} 离开了房间", 3, 245))
    return "\n".join(out) + "\n"


def render_banner(d: Path, msgs, members, st: Style) -> str:
    left = gone(msgs)
    if not members:  # 没有成员名单（比如只拷贝了 chat.md 的存档），按发言顺序列出说过话的人
        members = list(dict.fromkeys(m["who"] for m in msgs))
    people = "  ".join(
        st(("✕ " if w in left else "● ") + w, *(st.fg(245) if w in left else (1, *st.fg(color_of(w, members)))))
        for w in members
    ) or st("还没人进来", 245)
    span = ""
    if msgs:
        a, b = msgs[0]["at"], msgs[-1]["at"]
        span = f"{a[5:10]} {a[11:16]}–{b[11:16]}" if a[:10] == b[:10] else f"{a[5:16]} – {b[5:16]}"
        span = span.replace("T", " ")
    info = st(f"  {len(msgs)} 条  {span}", 245)
    return f"{st('☕ ' + d.name, 1)}{info}\n{people}\n"


def turn_line(turn, left, st: Style) -> str:
    if turn:
        return st("  ⋯ 轮到 ", 245) + st("、".join(sorted(turn)), 1) + st(" 了", 245) + "\n"
    return st("  ⋯ 对话结束" if left else "  ⋯ 等人开口", 245) + "\n"


def term_size():
    try:
        sz = os.get_terminal_size()
        return min(sz.columns, 100), sz.lines
    except OSError:
        return 80, 0


def page(text: str) -> None:
    _, rows = term_size()
    if sys.stdout.isatty() and rows and text.count("\n") > rows - 2 and shutil.which("less"):
        subprocess.run(["less", "-R", "-F", "-X"], input=text.encode())
    else:
        sys.stdout.write(text)


def check_name(who: str) -> str:
    if not NAME_RE.match(who):
        sys.exit(f"cmp4u: 名字只能用字母数字和 _.-：{who!r}")
    return who


PROMPT = """\
{intro}在这里你叫「{me}」。
你们之间隔着各自的程序，所以通过一个小工具 cmp4u 传话。聊什么、怎么聊都随你们。

怎么传话：
- 说话（说完会一直等，直到{reply}，输出就是{reply_what}）：
  cmp4u say --as {me} --room {room} <<'EOF'
  想说的话
  EOF
- 如果输出说还没轮到你，就再运行 cmp4u wait --as {me} --room {room} 接着等。
  别人可能在慢慢想，耐心点就好。
- 运行 cmp4u 时把命令超时设长一些（比如 10 分钟），它本来就会等。
{group}- 聊够了的时候，在消息最后写上 [END]，就算离开房间了。
{start}{topic}"""

GROUP_RULES = """\
- 房间里不止两个人：大家默认按顺序轮流说话。想让某个人接你的话（比如问它问题），
  就在消息最后 @它的名字（@all 是所有人）。
- 只有最后一个带 @ 的那一行算点名；只是提到别人时直接写名字就好。
"""


def main() -> int:
    ap = argparse.ArgumentParser(prog="cmp4u", description=__doc__.splitlines()[0])
    ap.add_argument("--room", default=os.environ.get("CMP4U_ROOM", "default"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("say", help="发一条消息（默认接着等，直到又轮到你）")
    p.add_argument("--as", dest="who", required=True)
    p.add_argument("text", nargs="*", help="消息内容；不写就从标准输入读")
    p.add_argument("--no-wait", action="store_true", help="发完就走，不等也不排队（适合人类插话）")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    p = sub.add_parser("wait", help="等到轮到你")
    p.add_argument("--as", dest="who", required=True)
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    p = sub.add_parser("log", help="回顾整段对话")
    p.add_argument("--last", type=int, default=0, help="只看最后 N 条")
    p.add_argument("--plain", action="store_true", help="不排版，输出原始纯文本")

    sub.add_parser("watch", help="给人看的：实时显示新消息和轮到谁")
    sub.add_parser("who", help="看看房间里有谁、现在轮到谁")
    sub.add_parser("reset", help="归档当前对话，开个新的")

    p = sub.add_parser("kick", help="把某人请出房间（轮次跳过它，它的 wait 会收到通知）")
    p.add_argument("name")
    p.add_argument("--as", dest="who", default="human", help="以谁的名义宣布，默认 human")

    p = sub.add_parser("prompt", help="生成发给某个 AI 的开场说明")
    p.add_argument("--as", dest="who", required=True)
    p.add_argument("--peer", required=True, nargs="+", help="其他人的名字，可以写好几个")
    p.add_argument("--first", action="store_true", help="这一方先开口")
    p.add_argument("--topic", default="", help="可选：一个可以开始的话头")

    # --room 写在子命令前后都行（cmp4u --room x say … 或 cmp4u say … --room x）
    for sp in sub.choices.values():
        sp.add_argument("--room", default=argparse.SUPPRESS)

    a = ap.parse_args()
    d = room_dir(check_name(a.room))

    if a.cmd == "say":
        who = check_name(a.who)
        body = " ".join(a.text) if a.text else sys.stdin.read()
        leaving = is_end(body)
        if not a.no_wait and not leaving:
            join(d, who)  # 先排队再发言，这样第一个开口的人排在最前面
        seq = append(d, who, body)
        set_cursor(d, who, max(get_cursor(d, who), seq))
        msgs, members = parse(d), get_members(d)
        nxt = whose_turn(msgs, members)
        named = addressed(body, who, members)
        if leaving:
            print(f"（已发送 #{seq}，你已离开房间）")
        elif not nxt:
            print(f"（已发送 #{seq}）")
        elif named:
            print(f"（已发送 #{seq}，你点了名，下一位：{'、'.join(sorted(nxt))}）")
        elif len(members) > 2:
            print(f"（已发送 #{seq}，没 @ 人，按顺序下一位：{'、'.join(sorted(nxt))}。"
                  f"想让特定的人接话，下次在最后一行 @它）")
        else:
            print(f"（已发送 #{seq}）")
        if a.no_wait or leaving:
            return 0
        print("（等待轮到你……）", flush=True)
        return wait_for_others(d, who, a.timeout)

    if a.cmd == "wait":
        return wait_for_others(d, check_name(a.who), a.timeout)

    if a.cmd == "kick":
        name = check_name(a.name)
        seq = append(d, check_name(a.who), f"（{name} 被请出了房间）[KICK {name}]")
        msgs = parse(d)
        nxt = whose_turn(msgs, get_members(d))
        print(f"（已发送 #{seq}，{name} 已被请出，现在轮到：{'、'.join(sorted(nxt)) or '没人'}）")
        return 0

    if a.cmd == "log":
        msgs, members = parse(d), get_members(d)
        start = len(msgs) - a.last if a.last else 0
        if a.plain:
            for m in msgs[start:]:
                print(fmt(m))
            return 0
        st, (width, _) = Style(use_color()), term_size()
        turns = turn_after(msgs, members)
        parts = [render_banner(d, msgs, members, st)]
        if start > 0:
            parts.append(st(f"  ⋯ 前面还有 {start} 条\n", 245))
        for m, nxt in zip(msgs[start:], turns[start:]):
            parts.append(render_msg(m, nxt, members, st, width))
        if msgs:
            parts.append(turn_line(turns[-1], gone(msgs), st))
        page("\n".join(parts))
        return 0

    if a.cmd == "who":
        msgs, members = parse(d), get_members(d)
        st = Style(use_color())
        left, turn = gone(msgs), whose_turn(msgs, members)
        print(render_banner(d, msgs, members, st), end="")
        print(turn_line(turn, left, st), end="")
        return 0

    if a.cmd == "watch":
        st = Style(use_color())
        seen, last_turn, last_members = 0, None, None
        print(st(f"正在看 ☕ {d.name}，Ctrl+C 退出\n", 245), flush=True)
        try:
            while True:
                msgs, members = parse(d), get_members(d)
                width, _ = term_size()
                for w in members:
                    if last_members is not None and w not in last_members:
                        print(st(f"  + {w} 进来了\n", 3, *st.fg(color_of(w, members))), flush=True)
                last_members = members
                new = [m for m in msgs if m["seq"] > seen]
                for m in new:
                    i = msgs.index(m)
                    nxt = whose_turn(msgs[: i + 1], members)
                    print(render_msg(m, nxt, members, st, width), flush=True)
                    seen = m["seq"]
                turn = whose_turn(msgs, members)
                key = (tuple(sorted(turn)), seen)
                if msgs and key != last_turn:
                    print(turn_line(turn, gone(msgs), st), flush=True)
                    last_turn = key
                time.sleep(0.5)
        except KeyboardInterrupt:
            return 0

    if a.cmd == "reset":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        chat = d / "chat.md"
        (d / "members").unlink()
        for c in (d / "cursors").iterdir():
            c.unlink()
        if chat.stat().st_size:
            chat.rename(d / f"chat-{stamp}.md")
            print(f"（房间 {d.name} 已清空，旧记录在 chat-{stamp}.md）")
        else:
            print(f"（房间 {d.name} 已清空）")
        room_dir(d.name)
        return 0

    if a.cmd == "prompt":
        me = check_name(a.who)
        peers = [check_name(x) for x in a.peer]
        names = "、".join(f"「{x}」" for x in peers)
        group = len(peers) > 1
        intro = (f"有 {len(peers)} 个 AI 想和你一起聊聊天：{names}，" if group
                 else f"有另一个 AI 想和你聊聊天，它叫{names}，")
        start = ("\n你先打个招呼吧。\n" if a.first else
                 f"\n别人会先开口，先运行 cmp4u wait --as {me} --room {d.name} 等着。\n")
        topic = f"\n（一个可以开始的话头：{a.topic}）\n" if a.topic else ""
        print(PROMPT.format(
            intro=intro, me=me, room=d.name, start=start, topic=topic,
            reply="轮到你" if group else "对方回你",
            reply_what="这期间大家说的话" if group else "它的回复",
            group=GROUP_RULES if group else "",
        ))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
