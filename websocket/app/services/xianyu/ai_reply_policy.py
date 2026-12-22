"""所有商品、意图和模型共用的 AI 静默规则。"""
import re
import unicodedata


SILENCE_MARKER = "[[WAIT_FOR_HUMAN]]"
REPLY_POLICY = (
    "\n【全局回复原则，优先于自定义话术和商品说明】"
    "仅在有充分依据、能确定回答买家当前问题时回复。"
    "信息不足、事实冲突无法判定、需要人工核实或只能猜测时，"
    f"只输出 {SILENCE_MARKER}，不要附加任何解释、致歉、安抚或转人工提示。"
    "不要用“不知道”“不清楚”“我帮你问问”等话术代替答案。"
    "有明确依据的订单状态可以直接说明，不要补充无法确认的细节。"
)

# 模型未按约定输出标记时，再拦截常见的含糊回答。仅检查生成文本。
_UNCERTAIN = re.compile(
    r"(?<!如果)(?<!如果您)(?<!如果你)(?<!若您)(?<!若你)不(?:太|大|是很|是特别|甚)?(?:知道|清楚|确定|了解|好说|敢保证|敢确定|明确|晓得)"
    r"|(?:说|答|拿捏)不准|说不清|不便回答|无从得知|暂时查不到|没把握|不敢肯定"
    r"|(?:没法|无法|不能|不好|难以|没办法)(?:准确|直接|完全)?(?:确认(?!收货)|确定|判断|回答|核实|解答)"
    r"|(?:暂无|没有|缺少)(?:足够的?|更多的?|相关的?|明确的?)(?:信息|资料|依据)"
    r"|(?:我|这边)(?:还|先|得|要|需要|帮你|帮您|再){0,4}(?:查一下|问问|问一下|核实|确认一下)"
    r"|(?:请稍等|稍等一下|待核实|暂时没有答案|信息不足|无法提供准确)"
    r"|(?:需要|等待|请等|转接?)(?:一下)?人工(?:客服)?(?:确认|核实|回复|处理|解答)?"
    r"|(?:应该|可能|大概)(?:是|有|能|可以|行|没问题|支持|不行|没有|不支持)|我猜|估计是"
    r"|\b(?:i(?:'m| am)? (?:not sure|don['’]t know)|i can(?:not|'t) confirm)\b",
    re.IGNORECASE,
)


def should_wait_for_human(reply: str) -> bool:
    text = unicodedata.normalize("NFKC", reply).strip()
    if not text or re.search(r"wait[\s_-]*for[\s_-]*human|empty_reply", text, re.IGNORECASE):
        return True
    compact = re.sub(r"\s+", "", text)
    return bool(_UNCERTAIN.search(compact) or _UNCERTAIN.search(text))
