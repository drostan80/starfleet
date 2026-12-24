/** A synopsis as plain text: AniList and others send <br> and <i> in it. Only for showing it. */
export function plainText(html) {
  if (!html) return '';
  const marked = html.replace(/\r/g, '').replace(/<br\s*\/?>\n?/gi, '\n').replace(/<\/p>/gi, '\n\n')
    .replace(/<\/?[a-z][^<>]*>/gi, '');
  const box = document.createElement('textarea'); // decodes &amp; and the like, runs nothing
  box.innerHTML = marked.replace(/</g, '&lt;');
  return box.value.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}
