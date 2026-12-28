// 服务端按 Unicode 码点记录物理页中的首次命中。切片前换算为 JS 偏移并核对原词。
export function locatePageMatch(text, offset, phrase) {
  let count = 0, start = 0;
  for (const character of text) {
    if (count === offset) break;
    count++; start += character.length;
  }
  if (!phrase || count !== offset || !text.startsWith(phrase, start)) {
    return {status:'missing', start:null, end:null};
  }
  return {status:'position', start, end:start + phrase.length};
}

// 与单册查词的 SQLite lower() 一致，只折叠 ASCII 字母，保留原页的字符位置。
const foldASCII = text => text.replace(/[A-Z]+/g, value => value.toLowerCase());

export function createPageMatchCursor(text, offset, phrase) {
  const initial = locatePageMatch(text, offset, phrase);
  if (initial.start === null) return null;
  const haystack = foldASCII(text), needle = foldASCII(phrase);
  let start = initial.start, ordinal = 0, total = 0;
  // 只记录当前位置；即使一页上有大量重复词，也不保存所有位置或生成同量 DOM。
  for (let i = haystack.indexOf(needle); i !== -1; i = haystack.indexOf(needle, i + 1)) {
    total++;
    if (i === start) ordinal = total;
  }
  return {
    get current() {
      const end = start + phrase.length;
      return {status:'position', start, end, start_offset:offset, quote:text.slice(start,end), ordinal, total};
    },
    get preview() {
      // 每侧至多 48 个码点，与单册查词的短片段相同。截取有限的 UTF-16 区间即可覆盖代理对。
      const end = start + phrase.length, radius = 48;
      const before = [...text.slice(Math.max(0,start - radius*2),start)].slice(-radius).join('');
      const after = [...text.slice(end,end + radius*2)].slice(0,radius).join('');
      return before + text.slice(start,end) + after;
    },
    move(direction) {
      if ((direction !== -1 && direction !== 1) || ordinal + direction < 1 || ordinal + direction > total) return false;
      const next = direction === 1 ? haystack.indexOf(needle, start + 1) : haystack.lastIndexOf(needle, start - 1);
      // 服务端用 Unicode 码点，浏览器用 UTF-16 切片；只换算两次命中之间的距离。
      for (const _ of text.slice(Math.min(start,next), Math.max(start,next))) offset += direction;
      start = next;
      ordinal += direction;
      return true;
    },
  };
}

// Coordinates are JavaScript string offsets, used only to slice this same text.
export function locateQuote(text, quote, startOffset, endOffset) {
  const result = status => ({status, start:null, end:null});
  if (!quote) return result('empty');
  if (startOffset != null || endOffset != null) {
    // A saved range identifies one occurrence. Never highlight a different
    // occurrence if the page or the stored coordinates have changed.
    if (!Number.isInteger(startOffset) || !Number.isInteger(endOffset)
        || endOffset - startOffset !== [...quote].length) return result('missing');
    const match = locatePageMatch(text, startOffset, quote);
    return match.start === null ? match : {...match, status:'span'};
  }
  const start = text.indexOf(quote);
  if (start === -1) return result('missing');
  // Advance one character, not the quote length: overlapping matches count too.
  if (text.indexOf(quote, start + 1) !== -1) return result('multiple');
  return {status:'unique', start, end:start + quote.length};
}
