import ast
import codecs
from collections import Counter
import heapq
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tokenize
import unicodedata
import warnings

from .gate import GateInputError, evidence


_INVISIBLE = re.compile(r'[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff]')
_PREFIX = re.compile(r'^(?:[\s>#*+_~`-]|\d+[.)、]|\(\d+\))+')
_LABEL = re.compile(
    r"(?:^|[(【\[〔。!?;—]|\s(?=[^\s:]{1,16}:))[\s#*_~`-]*(?:旁注|注解|注释|脚注|尾注|批注|附注|译(?:者)?注|编者按|编注|"
    r"作者(?:注|按|有话说|的话)|编者注|(?:ai|agent|助手)\s*(?:注(?:释|解)?|按|说明|备注)|备注|p\.?\s*s\.?|"
    r"(?:修改|修订|改动|润色|改写|调整|补充|编辑)说明|注|"
    r"(?:author|editor|translator|agent|ai)(?:['’]s)?\s+notes?|side\s*note|footnotes?|annotations?|"
    r"comments?|revision notes?|edit notes?|changes made|notes?)"
    r"(?:\s*\d+)?\s*(?::|[】〕)」』]|\](?!\()|\*\*|__|~~|`|$)", re.I)
_AGENT = re.compile(
    r"(?:^|[(【\[〔]|[。!?;])\s*(?:(?:好的|当然可以|没问题)[,！!。\s]*)?(?:"
    r"(?:以下|下面|以上)(?:就)?(?:是|为)(?:我为|[给为][你您]|按[你您]|根据[你您]|[你您](?:要|的|所需)|本次|修改|修订|润色|改写|重写|整理|最终|完整(?:版|正文)|正文|成稿|稿件|文章|小说|章节|文本|译文|版本|交付)|"
    r"这(?:就)?是(?:修改|改写|润色|修订|调整|重写)后的(?:版本|正文|稿件|文章)|p\.?s\.?\s+|"
    r"我已(?:经)?(?:按(?:照)?[你您要]|根据[你您]|为[你您]|完成修改)|"
    r"(?:我(?:已(?:经)?)?|已(?:经)?)(?:将|把)?(?:这篇|这段|原文的?)?(?:第[零一二三四五六七八九十百两\d]+[段章节句行]|开头|结尾|标题|正文|文章|段落|对话|文稿|原文|措辞|语气).{0,12}?(?:改成|改为|改写|重写|修改|调整|删掉|删去|润色|替换|精简)|"
    r"(?:我(?:已(?:经)?)?|已(?:经)?)(?:重新)?(?:修改|修订|改写|重写|润色|调整|删掉|删去|精简|替换|优化)了?(?:这篇|这段|原文的?)?(?:第.{1,5}[段章节句行]|开头|结尾|标题|正文|文章|段落|对话|文稿|原文|措辞|语气)|"
    r"(?:如|如果)(?:[你您])?(?:还)?需要?.{0,32}(?:我可以|请告诉我|随时告诉我|可以继续)|"
    r"(?:(?:sure|of course|certainly)[!,.\s]+)?here(?:['’]s| is| are) (?:your|the|a) (?:revised|edited|requested|updated|rewritten|polished|final|draft|text|article|translation|chapter|story)\b|"
    r"(?:let me know if you|if you(?:['’]d like| want| need).{0,40}I can|I(?:['’]ve| have) (?:revised|edited|rewritten|updated))\b)", re.I)
_TRAD = str.maketrans({
    '這': '这', '個': '个', '們': '们', '為': '为', '爲': '为', '與': '与', '給': '给',
    '來': '来', '時': '时', '會': '会', '說': '说', '讓': '让', '覺': '觉', '著': '着',
    '順': '顺', '開': '开', '頭': '头', '兩': '两', '話': '话', '並': '并', '併': '并',
    '寫': '写', '動': '动', '刪': '删', '換': '换', '潤': '润', '節': '节', '標': '标',
    '題': '题', '結': '结', '間': '间', '裡': '里', '兒': '儿', '處': '处', '後': '后',
    '內': '内', '終': '终', '將': '将', '經': '经', '請': '请', '僅': '仅', '參': '参',
    '隨': '随', '決': '决', '選': '选', '適': '适', '滿': '满', '訴': '诉', '聯': '联',
    '繫': '系', '繼': '继', '續': '续', '調': '调', '簡': '简', '優': '优', '壓': '压',
    '縮': '缩', '擴': '扩', '補': '补', '減': '减', '歸': '归', '攏': '拢', '頁': '页',
    '種': '种', '類': '类', '樣': '样', '還': '还', '點': '点', '無': '无', '須': '须',
    '讀': '读', '書': '书', '準': '准', '確': '确', '認': '认', '訂': '订', '編': '编',
    '輯': '辑', '劃': '划', '畫': '画', '聲': '声', '氣': '气', '體': '体', '實': '实',
    '現': '现', '發': '发', '對': '对', '從': '从', '於': '于', '達': '达', '進': '进',
    '過': '过', '問': '问', '嗎': '吗', '誰': '谁', '麼': '么', '幾': '几', '萬': '万',
    '億': '亿', '數': '数', '條': '条', '張': '张', '單': '单', '覆': '覆', '蓋': '盖',
    '驗': '验', '證': '证', '據': '据', '詳': '详', '細': '细', '範': '范', '圍': '围',
    '應': '应', '該': '该', '檢': '检', '測': '测', '試': '试', '執': '执', '環': '环',
    '邊': '边', '候': '候', '雖': '虽', '許': '许', '必': '必', '喜': '喜', '歡': '欢',
    '錯': '错', '誤': '误', '講': '讲', '舊': '旧', '剛': '刚', '總': '总', '無': '无',
    '麼': '么', '樣': '样', '願': '愿', '薦': '荐', '議': '议', '論': '论', '註': '注',
})
_SEM_ACTION = re.compile(
    r'(?:修改|修订|修正|修饰|改写|改动|改编|改成|改为|改好|改完|改掉|改过|改了|改一下|改顺|改过来|'
    r'改一改|改了改|改下|重写|重排|重新写|重新排|重新整理|重新组织|润色|调整|精简|替换|优化|'
    r'合并|合在|合到|合成|合起|合起来|合在一起|合好|合完|合了|'
    r'并在|并到|并成|并起|并入|并起来|并好|并了|并完|'
    r'拼接|拼在|拼到|拼成|拼起来|拼好|拼了|揉成|揉在|揉到|揉进|揉入|揉合|揉为|整合|整理|梳理|压缩|扩写|缩写|补写|补充|'
    r'删除|删去|删掉|删了|删减|削减|减掉|减了|减少|去掉|砍掉|去掉|'
    r'缩短|加长|延长|拉长|重组|重编|校对|校正|校订|润饰|统一|'
    r'挪动|挪到|挪至|挪了|移动|移走|移了|拆开|拆了|拆分|拆成|拆成了|调换|换掉|换了|重命名|'
    r'顺了顺|捋顺|捋了|捋了捋|收拢|归并|合拢|'
    r'加上了|加上|加了|补上|补了|插入|添上|添加|'
    r'压成|压了|缩成|缩了|扩成|扩了|分成了|分成|改成了|改为了|润过色|(?<![利湿])润过|'
    r'(?<![a-z])(?:edit(?:ed|ing)?|revis(?:e|ed|ing)|rewr(?:ite|ote|itten|iting)|merg(?:e|ed|ing)|'
    r'combin(?:e|ed|ing)|join(?:ed|ing)?|shorten(?:ed|ing)?|trim(?:med|ming)?|tighten(?:ed|ing)?|'
    r'condens(?:e|ed|ing)|compress(?:ed|ing)?|polish(?:ed|ing)?|clean(?:ed|ing)?\s+up|'
    r'reorganiz(?:e|ed|ing)|restructur(?:e|ed|ing)|reword(?:ed|ing)?|rephras(?:e|ed|ing)|'
    r'tweak(?:ed|ing)?|adjust(?:ed|ing)?|fix(?:ed|ing)?|chang(?:e|ed|ing)|updat(?:e|ed|ing)|'
    r'delet(?:e|ed|ing)|remov(?:e|ed|ing)|reduc(?:e|ed|ing)|expand(?:ed|ing)?|extend(?:ed|ing)?|'
    r'cut|split|mov(?:e|ed|ing)|add(?:ed|ing)?|'
    r'fold(?:ed|ing)?\s+together|collaps(?:e|ed|ing)|smooth(?:ed|ing)?|unif(?:y|ied|ying)|'
    r'rework(?:ed|ing)?|went\s+ahead\s+and)(?![a-z]))', re.I)
_SEM_LOCATION = re.compile(
    r'(?:这(?:个|一)?版(?:本)?|本版(?:本)?|此版(?:本)?|该版(?:本)?|上一?版(?:本)?|修改版|修订版|润色版|'
    r'终版|定稿|成稿|初稿|原稿|原文|稿件|稿子|文稿|正文|全文|全篇|整篇|整段|整章|文章|章节|段落|句子|文本|译文|'
    r'第[零一二三四五六七八九十百两\d]+(?:段|句|行|章|节|部分|自然段|句话)|'
    r'(?:开头|结尾|末尾|最后|最末|最前|前面|后面|中间|(?<!的)首尾|上文|下文|前文|后文|以上|以下|前述|'
    r'首段|尾段|前段|后段|末段|文首|文末|篇首|篇尾|段首|段尾)'
    r'(?:的)?(?:那|这)?(?:[一二三四五六七八九十两\d]+)?(?:段落|段|句|行|章|节|部分|自然段|句话|文字?|版本)|'
    r'(?:这|那)(?:两|三|四|五|几|\d+)(?:段落|段|句|行|章|节|部分|句话|自然段)|'
    r'(?:这|那|该|此)(?:一)?(?:段落|段|句|行|章|节|部分|自然段|句话|文字?|版本)|'
    r'(?:前|后|上|下)(?:两|三|几|\d+)?(?:段落|段|句|行|章|节|部分)|'
    r'(?:开头|结尾|(?<!的)首尾|文首|文末|篇首|篇尾|段首|段尾)'
    r'(?![的]?(?:[一二三四五六七八九十两\d]|那|这)|(?:段落|段|句|行|章|节|部分|自然段|句话|文字?))|'
    r'(?<!的)(?:上面|下面|上文|下文|前文|后文|以上|以下|前述|此处|该处)'
    r'(?=(?:是|为|已|所|(?:的)?(?:那|这)|的?(?:版本|段落|段|句|行|章|节|部分|自然段|句话|文字?|内容)|'
    r'[一二三四五六七八九十两\d]+(?:段落|段|句|行|章|节|部分)))|'
    r'(?<![a-z])(?:(?:the|this|that|your|my|our|a|an)\s+)?'
    r'(?:(?:revised|edited|updated|final|new|latest|whole|entire|opening|closing|first|last|second|third|'
    r'previous|original|bottom|top|middle|two|three|four|five|few|\d+)\s+){0,3}'
    r'(?:version|draft|text|article|manuscript|chapter|story|piece|copy|document|translation|paragraphs?|'
    r'sentences?|lines?|sections?|chapters?|opening|beginning|ending|end|middle|part|bits?|passages?)(?![a-z]))',
    re.I)
_SEM_TONE = re.compile(
    r'(?:'
    r'(?:你|您|大家|读者)(?:可以|可|就|直接|尽管|放心|随意|看着|看着来|按需|根据需要|酌情|先|自己)*'
    r'(?:用|使用|拿去|拿走|采用|参考|看(?:看|一下)?|过目|审阅|处理|决定|定|选)'
    r'(?:一下|吧|就行|就可以|即可|就好|就成|好了|用|看看|吗|么|行不行|合不合适|满不满意|怎么样|这样行吗|行吗|好吗|可以吗)?|'
    r'(?:请|直接|尽管|放心|随意|按需|根据需要|酌情)(?:用|使用|拿去|拿走|采用|参考|看(?:看|一下)?|'
    r'过目|审阅|指正|查收|验收)(?:一下|吧|就行|就可以|即可|就好|就成|好了|用)?|'
    r'拿去(?:用|吧|就行|就可以|即可|就好)?|(?:可以|能)用了?|'
    r'(?:请|直接|尽管|放心|随意|按需|根据需要|酌情|拿去)(?:把)?(?:发|交)(?=$|吧|啊|呀|了|出去|给|就|即可|好|成|用)|'
    r'(?:请|直接|尽管|放心|随意|按需|根据需要|酌情|拿去)(?:把)?(?:发布|发送|交付|提交)(?:一下|出去|吧|就行|就可以|即可|就好|就成|好了)?|'
    r'(?:发|交)(?:出去|吧|就行|就好|即可|就成|好了)|'
    r'(?:已|已经)?(?:给|替|帮|为)(?:你|您).{0,8}?(?=(?:[改修润删调整优合拼揉换移挪拆缩扩补添插重简压校清收归捋顺加减去切分]))|'
    r'(?:这样|那样|这么|那么)(?:就|会|更|比较|比原来|比之前)?(?:好|自然|通顺|流畅|顺眼|清楚|简洁|合适|得体|舒服|生动|准确|干净|紧凑|完整)(?:多了|一些|点|了|吧)?|'
    r'(?:这样|那样|先这样|就这样)(?:就)?(?:行|好|可以|用|用吧|就行|就好|即可|成)(?:吧|就行|就好|即可)?|'
    r'(?:仅供)?参考(?:一下)?|(?:希望|愿)(?:你|您)?(?:喜欢|满意|用得上|觉得(?:合适|不错|可以))|'
    r'(?:如需|如果需要|需要的话|有需要|要是需要|若需要|如果你?(?:还)?(?:需要|想|要))'
    r'(?:可以|可|再|随时)?(?:改|调整|修改|润色|替换|说|告诉|联系|找我|继续|提|加|换)|'
    r'(?:随时|有事|有需要|需要|如果|若)(?:你|您)?(?:可以|可)?(?:再|继续)?'
    r'(?:改|调整|修改|润色|优化|换|告诉|联系|找|喊)(?:我|我一声|我一下)?|'
    r'(?:可以|可|随时)(?:再|继续)(?:改|调整|修改|润色|优化|换)|'
    r'(?:随时|有事|有需要|需要)(?:可以)?(?:告诉|联系|找|喊)我(?:一声|就行|即可|吧)?|'
    r'(?:你|您)?看着(?:办|来|定|决定|用|处理|安排)(?:吧|就行|就好|即可)?|'
    r'(?:由|随|听|让)(?:你|您)(?:决定|定|安排|看着办|办|用|来)?|'
    r'(?:你|您)(?:自己|自行)(?:决定|定|处理|用|看着办)|'
    r'(?:请|你|您)?(?:过目|审阅|指正|查收)(?:一下|吧|就行)?|'
    r'(?:(?:请|你|您)(?:来|再|直接)?验收|验收(?:一下|吧|就行))|'
    r'(?:看看|看一下)(?:行不行|可不可以|合不合适|满不满意|怎么样|效果|意见)?|'
    r'(?<![a-z])(?:feel\s+free|go\s+ahead|please\s+feel\s+free)\s+to\s+(?:use|take|reuse|edit|adjust|change|modify|share)|'
    r'(?<![a-z])(?:you\s+can|you\s+may|you\s+should|just|simply|please)\s+(?:just\s+)?(?:use|take|keep|reuse)(?![a-z])|'
    r'(?<![a-z])(?:use|take|keep)\s+(?:it|this|that|this\s+version|the\s+draft|it\s+as\s+is|as\s+is|directly|straight\s+away)(?![a-z])|'
    r'(?<![a-z])(?:as\s+you\s+see\s+fit|up\s+to\s+you|your\s+call|for\s+your\s+review|hope\s+this\s+helps|'
    r'hope\s+you\s+(?:like|enjoy|find\s+it)|let\s+me\s+know\s+if|happy\s+to\s+(?:adjust|change|edit|revise)|'
    r'ready\s+to\s+use|good\s+to\s+go|use\s+whichever)(?![a-z])|'
    r'(?<![a-z])if\s+you\s+(?:want|need|would\s+like|prefer)\b.{0,60}?(?:change|adjust|edit|tweak|revise)'
    r')', re.I | re.S)
_ATTRIB_BEFORE = re.compile(
    r'(?:说|道|问|答|喊|叫|笑|叹|念|读|写|补充|低语|回应|回答|反问|追问|嘀咕|嘟囔|开口|'
    r'said|says|asked|asks|replied|replies|whispered|whispers|shouted|shouts|added|adds|'
    r'muttered|mutters|answered|answers|exclaimed|exclaims|cried|cries|continued|continues|'
    r'nodded|smiled)(?:\s*[,，:：]?\s*)$', re.I)
_ATTRIB_AFTER = re.compile(
    r'^(?:(?:他们|她们|我们|你们|他|她|我|你|您|大家|众人|有人|那人|这人|he|she|they|i|you|'
    r'[A-Z][a-z]+|[\u4e00-\u9fff]{1,3})\s*'
    r'(?:把|将|说|道|问|答|喊|叫|笑|叹|看|望|拿|推|递|接|放|站|坐|走|转|低|抬|点|摇|皱|抿|'
    r'伸|收|握|捏|拍|敲|翻|合|摊|轻|淡|缓|冷|沉|开|应|继续|接着|同时|一边|也|又|便|就|却|已|'
    r'said|says|asked|asks|replied|replies|whispered|whispers|shouted|shouts|added|adds|'
    r'muttered|mutters|answered|answers|exclaimed|exclaims|cried|cries|continued|continues|'
    r'nodded|smiled))', re.I)
_HTML = re.compile(r'<!--[\s\S]*?(?:-->|\Z)')
_PYTHON = {'.py', '.pyi', '.pyw'}
_SLASH = set('.js .jsx .mjs .cjs .ts .tsx .mts .cts .java .kt .kts .swift .c .h .cc .cpp .hpp .cs .go .rs .dart .scala .vue .php .scss .less .jsonc'.split())
_HASH = {'.sh', '.bash', '.zsh', '.rb', '.ps1', '.yaml', '.yml', '.toml'}
_DOCUMENT = {'.md', '.markdown', '.mdx', '.txt', '.rst', '.html', '.htm', '.xml', '.svg'}
_STRINGS = r'''"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`'''
_BLOCK = r'/\*[\s\S]*?(?:\*/|\Z)'
_SLASH_TOKENS = re.compile(_STRINGS + r'|(?P<mark>//[^\n]*|' + _BLOCK + ')')
_HASH_TOKENS = re.compile(_STRINGS + r'|(?P<mark>(?<!\S)#[^\n]*)')
_SQL_TOKENS = re.compile(_STRINGS + r'|(?P<mark>--[^\n]*|' + _BLOCK + ')')
_CSS_TOKENS = re.compile(_STRINGS + r'|(?P<mark>' + _BLOCK + ')')
_SHEBANG = re.compile(r'#![ \t]*(?:/(?:usr/(?:local/)?|opt/homebrew/)?bin/|/usr/bin/env[ \t]+)(python(?:[23](?:\.\d+)?)?|(?:ba|z|da|k)?sh|node|ruby|swift|php)[ \t]*')
_ENCODING = re.compile(r'#\s*(?:-\*-\s*coding[:=]\s*([-\w.]+)\s*-\*-|coding[:=]\s*([-\w.]+))\s*', re.ASCII)
_GO_TERM = r'(?:!?\(\s*)*!?[\w.]+(?:\s*\))*'
_GO_BUILD = re.compile(r'//go:build[ \t]+' + _GO_TERM + r'(?:\s*(?:&&|\|\|)\s*' + _GO_TERM + r')*')
_SCRIPTS = {'.js': {'.js', '.mjs', '.cjs', '.ts'}, '.rb': {'.rb'}, '.php': {'.php'},
            '.swift': {'.swift'}, '.sh': {'.sh', '.bash', '.zsh'}}


def _compact_lines(lines, quotes=True):
    starts, position = [], 0
    for _, line in lines:
        starts.append(position)
        position += len(line) + 1
    source = '\n'.join(line for _, line in lines)
    out, numbers, exempt, spans = [], [], [], []
    stack, pending = [], False
    for line_index, (number, line) in enumerate(lines):
        base = starts[line_index]
        for column, original in enumerate(line):
            ch = original.translate(_TRAD).lower()
            if quotes and ch in '“「『':
                stack.append(({'“': '”', '「': '」', '『': '』'}[ch], base + column, len(out)))
                pending = False
                continue
            if quotes and ch in '”」』':
                if stack and stack[-1][0] == ch:
                    _, start, compact_start = stack.pop()
                    spans.append((start, base + column + 1, compact_start, len(out)))
                pending = False
                continue
            if quotes and ch == '"':
                if stack and stack[-1][0] == '"':
                    _, start, compact_start = stack.pop()
                    spans.append((start, base + column + 1, compact_start, len(out)))
                else:
                    stack.append(('"', base + column, len(out)))
                pending = False
                continue
            if quotes and ch in '‘':
                stack.append(('’', base + column, len(out)))
                pending = False
                continue
            if quotes and ch in '’':
                if stack and stack[-1][0] == '’':
                    _, start, compact_start = stack.pop()
                    spans.append((start, base + column + 1, compact_start, len(out)))
                pending = False
                continue
            if quotes and ch == "'":
                pending = False
                continue
            if ch.isspace():
                pending = True
                continue
            category = unicodedata.category(ch)
            if category.startswith(('P', 'S')):
                if category.startswith('P'):
                    pending = True
                continue
            if not ch.isalnum():
                pending = True
                continue
            if pending and out and out[-1].isascii() and out[-1].isalnum() and ch.isascii() and ch.isalnum():
                out.append(' ')
                numbers.append(number)
                exempt.append(False)
            pending = False
            out.append(ch)
            numbers.append(number)
            exempt.append(False)
    if quotes and spans:
        deltas = [0] * (len(out) + 1)
        for start, end, compact_start, compact_end in spans:
            if compact_start < compact_end and _quote_attributed(source, start, end):
                deltas[compact_start] += 1
                deltas[compact_end] -= 1
        depth = 0
        for index in range(len(out)):
            depth += deltas[index]
            if depth:
                exempt[index] = True
    return ''.join(out), numbers, exempt


def _quote_attributed(source, start, end):
    raw_before = source[max(0, start - 80):start]
    raw_after = source[end:end + 120]
    if not re.search(r'\w', raw_before) and not re.search(r'\w', raw_after):
        return False
    before = raw_before.translate(_TRAD).lower()
    before = re.split(r'[。!?！？.]', before)[-1].strip()
    after = raw_after.translate(_TRAD).lower().lstrip()
    after = re.split(r'[。!?！？.]', after, maxsplit=1)[0]
    return bool(_ATTRIB_BEFORE.search(before) or _ATTRIB_AFTER.match(after))


def _semantic_span(text, exempt):
    def outside(pattern):
        return [
            (match.start(), match.end())
            for match in pattern.finditer(text)
            if not all(exempt[match.start():match.end()])
        ]
    action, location, tone = outside(_SEM_ACTION), outside(_SEM_LOCATION), outside(_SEM_TONE)
    filtered = []
    tone_index = 0
    for start, end in action:
        while tone_index < len(tone) and tone[tone_index][1] <= start:
            tone_index += 1
        if tone_index == len(tone) or tone[tone_index][0] >= end:
            filtered.append((start, end))
    action = filtered
    if not (action and location and tone):
        return None
    groups = action, location, tone
    spans = sorted((start, end, kind) for kind, items in enumerate(groups) for start, end in items)
    heaps = ([], [], [])
    right = 0
    best = None
    index = 0
    while index < len(spans):
        left = spans[index][0]
        while right < len(spans) and spans[right][0] <= left + 180:
            start, end, kind = spans[right]
            heapq.heappush(heaps[kind], (end, right))
            right += 1
        for heap in heaps:
            while heap and spans[heap[0][1]][0] < left:
                heapq.heappop(heap)
        if all(heaps):
            chosen = [heap[0][1] for heap in heaps]
            start = min(spans[item][0] for item in chosen)
            end = max(spans[item][1] for item in chosen)
            if end - start <= 180:
                key = end - start, start
                if best is None or key < best:
                    best = key
        index += 1
    return best[1] if best else None


def _semantic_issues(lines, quotes=True):
    text, numbers, exempt = _compact_lines(lines, quotes)
    offset = _semantic_span(text, exempt)
    if offset is not None:
        number = numbers[offset]
        line = next((value for item, value in lines if item == number), '')
        yield number, '正文旁注或注释', line


def _prose(text, *, quotes=True):
    text = _INVISIBLE.sub('', unicodedata.normalize('NFKC', text))
    lines, issues = [], []
    for number, line in enumerate(text.splitlines(), 1):
        line = _PREFIX.sub('', line.strip())
        lines.append((number, line))
        if '<!--' in line or re.search(r'\[\^[^\]\s]+\]', line) or _LABEL.search(line):
            issues.append((number, 0, '正文旁注或注释', line))
        if _AGENT.search(line):
            issues.append((number, 1, 'Agent 前后话术', line))
    issues.extend((number, 2, reason, line) for number, reason, line in _semantic_issues(lines, quotes))
    issues.sort(key=lambda item: (item[0], item[1]))
    seen = set()
    for number, _, reason, line in issues:
        key = number, reason
        if key in seen:
            continue
        seen.add(key)
        yield number, reason, line


def _interpreter(text):
    match = _SHEBANG.fullmatch(text.partition('\n')[0])
    if match:
        name = match[1]
        if name.startswith('python'):
            return '.py'
        return {'node': '.js', 'ruby': '.rb', 'swift': '.swift', 'php': '.php'}.get(name, '.sh')


def _python(text):
    first = text.partition('\n')[0].strip()
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type != tokenize.COMMENT:
            continue
        number, column = token.start
        if token.start == (1, 0) and _interpreter(text) == '.py':
            continue
        cookie = _ENCODING.fullmatch(token.string)
        if cookie and not token.line[:column].strip() and (number == 1 or number == 2 and (not first or first.startswith('#!'))):
            try:
                codec = codecs.lookup(cookie[1] or cookie[2])
                if text.encode().decode(codec.name) == text:
                    continue
            except (LookupError, UnicodeError):
                pass
        yield number, 'Python 注释', token.string
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node, clean=False) is not None:
                yield node.body[0].lineno, 'Python docstring', ast.get_source_segment(text, node.body[0])


_JS = frozenset('.js .jsx .mjs .cjs .ts .tsx .mts .cts'.split())
_JS_TOKEN = re.compile(r'[\w$]+|\+\+|--|=>|\?\.|\.{3}|.', re.S)
_JS_PREFIX = frozenset('return throw case delete void typeof new in instanceof yield await else do default extends'.split())
_JS_CONTROL = frozenset('if for while with switch catch'.split())
_JS_EOL = re.compile(r'[\n\r\u2028\u2029]')


def _js_regexp_end(text, start):
    i, in_class = start + 1, False
    while i < len(text) and not _JS_EOL.match(text, i):
        c = text[i]
        if c == '\\':
            if _JS_EOL.match(text, i + 1):
                break
            i += 2
            continue
        if c == '/' and not in_class:
            return i + 1
        if c == '[':
            in_class = True
        elif c == ']':
            in_class = False
        i += 1
    return None


def _js_comments(text, i):
    stack, bodies = [], {}
    before_async = ''
    previous, quote, operand = '', '', True
    while i < len(text):
        c = text[i]
        if quote:
            if c == '\\':
                i += 3 if text.startswith('\\\r\n', i) else 2
            elif quote == '`' and text.startswith('${', i):
                stack.append('template')
                previous, quote, operand = '${', '', True
                i += 2
            else:
                if c == quote or (quote != '`' and _JS_EOL.match(text, i)):
                    previous, quote, operand = 'literal', '', False
                i += 1
            continue
        if c.isspace():
            i += 1
            continue
        if c in ("'", '"', '`'):
            quote = c
            i += 1
            continue
        if text.startswith('//', i):
            line_end = _JS_EOL.search(text, i + 2)
            end = line_end.start() if line_end else len(text)
            yield i, text[i:end]
            i = end
            continue
        if text.startswith('/*', i):
            close = text.find('*/', i + 2)
            end = close + 2 if close >= 0 else len(text)
            yield i, text[i:end]
            i = end
            continue
        if c == '/' and operand and not (i and text[i - 1] == '<'):
            end = _js_regexp_end(text, i)
            if end is not None:
                previous, operand, i = 'literal', False, end
                continue
        token = _JS_TOKEN.match(text, i)[0]
        i += len(token)
        if token in ('(', '[', '{'):
            if token == '(' and previous in _JS_CONTROL:
                stack.append('for' if previous == 'for' else 'control')
            elif token == '{' and len(stack) in bodies:
                stack.append(bodies.pop(len(stack)))
            elif token == '{' and previous in ('', ')', 'else', 'do', 'try', 'finally', ';'):
                stack.append('block')
            else:
                stack.append(token)
            operand = True
        elif token in (')', ']', '}'):
            bodies.pop(len(stack), None)
            opened = stack.pop() if stack else None
            if token == '}' and opened == 'template':
                quote = '`'
            operand = opened in ('for', 'control', 'block')
        elif c.isalnum() or c in '_$':
            if previous in ('.', '?.'):
                token = 'property'
            if token == 'async':
                before_async = previous
            if token in ('function', 'class'):
                lead = before_async if previous == 'async' else previous
                bodies[len(stack)] = 'block' if lead in ('', ';', '{', '}', 'export', 'default', 'declare', 'abstract') else 'value'
            if token == 'of' and not operand and stack and stack[-1] == 'for' and previous not in ('let', 'const', 'var'):
                stack[-1] = 'control'
                operand = True
            else:
                operand = token in _JS_PREFIX
        elif token == ';':
            bodies.pop(len(stack), None)
            if stack and stack[-1] == 'for':
                stack[-1] = 'control'
            operand = True
        elif token not in ('++', '--', '!'):
            operand = token not in ('.', '?.')
        previous = token


def _tokens(text, pattern, suffix):
    offset, number = 0, 1
    if text.startswith('#!') and not (suffix == '.rs' and text.startswith('#![')):
        if suffix not in _SCRIPTS.get(_interpreter(text), ()):
            yield 1, '非工具指令', text.partition('\n')[0]
        offset = len(text.partition('\n')[0])
    marks = (_js_comments(text, offset) if suffix in _JS else
             ((m.start(), m['mark']) for m in pattern.finditer(text, offset) if m['mark']))
    for position, value in marks:
        number += text.count('\n', offset, position)
        if suffix in _JS:
            number += len(re.findall(r'\r(?!\n)|[\u2028\u2029]', text[offset:position]))
        offset = position
        if suffix == '.swift' and not offset and re.fullmatch(r'// swift-tools-version: *\d+\.\d+(?:\.\d+)?[ \t]*', value):
            continue
        if suffix == '.go' and not text[:offset].strip() and _GO_BUILD.fullmatch(value.rstrip()) and value.count('(') == value.count(')'):
            continue
        yield number, '代码注释', value


def _head(path):
    env = dict(PATH=os.defpath, LC_ALL='C', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0')
    result = subprocess.run(['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
                             'cat-file', 'blob', 'HEAD:./' + path.name], cwd=path.parent, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        stderr = re.sub(rb'^(?:git: warning: confstr\(\) failed [^\n]*DARWIN_USER_TEMP_DIR[^\n]*\n)+', b'', result.stderr)
        if stderr.startswith((b'fatal: not a git repository', b'fatal: invalid object name \'HEAD\'', b'fatal: path ')):
            return ''
        raise GateInputError(f'{path}:1: 无法读取本地基线')
    return result.stdout.decode('utf-8-sig').replace('\r\n', '\n')


def _marks(text, suffix):
    if suffix == '.gitignore':
        for number, line in enumerate(text.splitlines(), 1):
            if line.startswith('#'):
                yield number, '代码注释', line
    elif suffix in _PYTHON:
        yield from _python(text)
    elif suffix in _DOCUMENT:
        yield from _prose(text)
    else:
        pattern = _HASH_TOKENS if suffix in _HASH else {'.sql': _SQL_TOKENS, '.css': _CSS_TOKENS}.get(suffix, _SLASH_TOKENS)
        yield from _tokens(text, pattern, suffix)
    if suffix in _DOCUMENT or suffix == '.vue':
        for match in _HTML.finditer(text):
            yield text.count('\n', 0, match.start()) + 1, 'HTML 注释', match[0]


def _scan(path, text, kind):
    suffix = path.name if path.name == '.gitignore' else path.suffix.lower() or _interpreter(text)
    code = kind in ('code', 'script')
    supported = suffix in _PYTHON | _SLASH | _HASH | _DOCUMENT | {'.sql', '.css', '.json', '.gitignore'}
    if not supported and code:
        raise GateInputError(f'{path}:1: 不支持此文件类型，无法检查代码注释')
    if not code:
        if suffix in _DOCUMENT:
            return next(_marks(text, suffix), None)
        issue = next(_prose(text, quotes=False), None)
        if issue:
            return issue
        return next(_marks(text, suffix), None) if supported else None
    previous = Counter((reason, value) for _, reason, value in _marks(_head(path), suffix))
    for number, reason, value in _marks(text, suffix):
        if not previous[reason, value]:
            return number, reason, value
        previous[reason, value] -= 1


def _linked(path):
    for parent in path.absolute().parents:
        if not parent.is_symlink():
            continue
        if sys.platform == 'darwin' and str(parent) in ('/tmp', '/var', '/etc') and parent.resolve() == Path('/private') / parent.name:
            continue
        return True
    return False


def check_files(kind, paths, credentials):
    if isinstance(paths, (str, Path)):
        paths = [paths]
    if paths is not None and not isinstance(paths, (list, tuple)):
        raise GateInputError('delivery_files 必须是文件路径列表')
    if not paths and kind in ('writing', 'novel_writing', 'code', 'script'):
        raise GateInputError('请用 --delivery-file 提供实际交付文件')
    for item in paths or ():
        if not isinstance(item, (str, Path)) or not str(item).strip():
            raise GateInputError('delivery_files 需要非空文件路径')
        path = Path(item)
        try:
            if not evidence(path) or _linked(path):
                raise GateInputError(f'{path}:1: 交付文件须为非空常规文件，路径不能含软链')
            if any(path.samefile(other) for other in credentials if isinstance(other, (str, Path)) and other and Path(other).exists()):
                raise GateInputError(f'{path}:1: 交付文件必须独立于任务卡、日志与其他凭据')
            text = path.read_text(encoding='utf-8-sig')
            if not _INVISIBLE.sub('', text).strip() or '\x00' in text:
                raise GateInputError(f'{path}:1: 交付内容须为非空文本')
            issue = _scan(path, text, kind)
            if issue:
                raise GateInputError(f'{path}:{issue[0]}: 禁止新增{issue[1]}')
        except GateInputError:
            raise
        except (SyntaxError, tokenize.TokenError, RecursionError) as exc:
            number = exc.args[1][0] if isinstance(exc, tokenize.TokenError) else getattr(exc, 'lineno', 1)
            raise GateInputError(f'{path}:{number}: 无法解析 Python 交付文件或基线') from None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise GateInputError(f'{path}:1: 无法读取交付文件或本地基线') from None
