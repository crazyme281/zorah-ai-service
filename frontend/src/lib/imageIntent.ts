/**
 * Does this chat message ask for a picture to be made ("create a picture of a
 * car", "draw me a red house")? If so the chat sends it to the image engine
 * instead of the text model - a text model can only answer with ASCII art.
 *
 * Deliberately conservative: a missed picture request just goes to the text
 * model as before, whereas a false positive would hijack a normal question.
 */
const VERB = "(?:create|make|draw|generate|paint|design|produce|sketch|illustrate|render|show me|give me)";
const NOUN = "(?:picture|image|photo|photograph|drawing|illustration|painting|artwork|art|pic|sketch|poster|wallpaper)";
// Questions about images/drawing, or software work that merely mentions them.
const NOT_A_REQUEST =
  /\b(how (do|can|could|to|would)|what is|what's|why|explain|tutorial|code|python|javascript|typescript|html|css|svg|react|component|function|script|api|database|website|app|photoshop|canva|figma|excel|word|powerpoint|docker|image of the|describe)\b/;
// "draw a conclusion", "picture frame", "image processing": same words, different meaning.
const OTHER_MEANING =
  /\bdraw(ing)? (a |the |some )?(conclusion|conclusions|attention|inspiration|water|blood|power|from|on|up|back|near|out|lots)\b|\b(picture|photo) (frame|book|perfect|day|hook|hanging)\b|\bimage (processing|recognition|classification|quality|size|file|format|URL|link)\b/i;

export function detectImageRequest(text: string): string | null {
  const t = text.trim();
  if (t.length < 4 || t.length > 400 || t.includes("\n\n")) return null;
  const lower = t.toLowerCase();
  if (NOT_A_REQUEST.test(lower) || OTHER_MEANING.test(lower)) return null;
  const withNoun = new RegExp(`\\b${VERB}\\b[^.?!]{0,40}\\b${NOUN}s?\\b`).test(lower);
  const drawDirect = /^(please |pls |can you |could you |kindly )?(draw|sketch|paint)\b/.test(lower);
  return withNoun || drawDirect ? t : null;
}
