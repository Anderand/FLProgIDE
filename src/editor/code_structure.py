"""Small lexical scan for highlighting and bracket navigation (not a C++ parser)."""
import re

KEYWORDS = "alignas alignof auto bool break case char class const constexpr continue default delete do double else enum explicit extern false float for friend if inline int long namespace new nullptr operator private protected public register return short signed sizeof static struct switch template this throw true try typedef typename union unsigned using virtual void volatile while override final uint8_t uint16_t uint32_t int8_t int16_t int32_t String".split()
TOKENS = re.compile(
    r'(?P<raw>(?:u8|u|U|L)?R"(?P<delim>[^ ()\\\t\r\n]{0,16})\([\s\S]*?\)(?P=delim)")'
    r'|(?P<comment>//[^\n]*|/\*[\s\S]*?(?:\*/|\Z))'
    r'|(?P<string>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
    r'|(?P<preproc>^[ \t]*#[ \t]*\w+)'
    r'|(?P<number>\b(?:0x[\da-fA-F]+|\d+(?:\.\d+)?)\b)'
    r'|(?P<keyword>\b(?:' + '|'.join(KEYWORDS) + r')\b)', re.M)

def scan(source):
    spans = []
    masked = list(source)
    for match in TOKENS.finditer(source):
        tag = 'string' if match.lastgroup == 'raw' else match.lastgroup
        spans.append((tag, match.start(), match.end()))
        if tag in ('comment', 'string'):
            for offset in range(match.start(), match.end()):
                if masked[offset] != '\n':
                    masked[offset] = ' '
    pairs, stack = {}, []
    closing = {')': '(', ']': '[', '}': '{'}
    for offset, char in enumerate(masked):
        if char in '([{':
            stack.append((char, offset))
        elif char in closing and stack and stack[-1][0] == closing[char]:
            _opening, start = stack.pop()
            pairs[start], pairs[offset] = offset, start
    return spans, pairs


def function_symbols(source):
    """List ordinary C/C++ function bodies for local navigation, without an LSP."""
    spans, pairs = scan(source)
    masked = list(source)
    for tag, start, end in spans:
        if tag in ('comment', 'string'):
            for pos in range(start, end):
                if masked[pos] != '\n':
                    masked[pos] = ' '
    plain = ''.join(masked)
    pattern = re.compile(r'([\w:~]+)\s*\([^;{}]*\)\s*(?:(?:const|override|final|noexcept)\s*)*$')
    result = []
    for opening, closing in sorted(pairs.items()):
        if opening >= closing or source[opening] != '{':
            continue
        begin = max(0, opening-2000)
        match = pattern.search(plain[begin:opening])
        if match and match.group(1) not in ('if', 'for', 'while', 'switch', 'catch'):
            result.append((match.group(1), begin+match.start(1)))
    return result
