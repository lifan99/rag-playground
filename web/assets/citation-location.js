// Coordinates are JavaScript string offsets, used only to slice this same text.
export function locateQuote(text, quote) {
  const result = status => ({status, start:null, end:null});
  if (!quote) return result('empty');
  const start = text.indexOf(quote);
  if (start === -1) return result('missing');
  // Advance one character, not the quote length: overlapping matches count too.
  if (text.indexOf(quote, start + 1) !== -1) return result('multiple');
  return {status:'unique', start, end:start + quote.length};
}
