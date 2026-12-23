"""Semantic Markdown extraction from the provider's visible assistant DOM.

Plain DOM text drops list markers and table cell boundaries. This conservative
serializer preserves Markdown structure before sending it to Rich. The browser
still owns the DOM; Python receives only a string and never renders HTML.
"""

ANSWER_TO_MARKDOWN_JS = r"""root => {
    const clone = root.cloneNode(true);
    clone.querySelectorAll(
        'button, [role="button"], svg, nav, footer, [aria-hidden="true"], [data-copy-button], ' +
        '[data-testid*="reasoning" i], [data-testid*="thinking" i], ' +
        '[aria-label*="reasoning" i], [aria-label*="thinking" i], ' +
        '[class*="reasoning" i], [class*="thinking" i]'
    ).forEach(node => node.remove());

    const text = node => (node.textContent || '').replace(/\u00a0/g, ' ');
    // A plain-text DOM node must remain byte-for-byte compatible with the
    // previous gateway extractor. In particular, intentional spaces before
    // interior newlines may be part of an echoed prompt or response.
    if (clone.childNodes.length === 1 && clone.firstChild.nodeType === 3)
        return text(clone).replace(/\r\n?/g, '\n').trim();
    const inlineTags = new Set(['a', 'span', 'b', 'strong', 'em', 'i', 'u', 's', 'del', 'code', 'small', 'sup', 'sub']);
    const lines = value => String(value || '').replace(/\r\n?/g, '\n').replace(/[ \t]+\n/g, '\n').trim();
    function fenceSource(source, lang = '') {
        const maxTicks = Math.max(2, ...Array.from(source.matchAll(/`+/g), m => m[0].length));
        const fence = '`'.repeat(maxTicks + 1);
        return `${fence}${lang}\n${source}\n${fence}`;
    }
    // Some providers render a fenced block as a generic code widget rather
    // than PRE. A complete edit envelope must never be serialized as an
    // inline code span, or the language header and wrapping ticks leak into
    // the explanation. Recognize only an isolated, complete edit widget;
    // a container that also has real assistant prose is handled normally.
    function editCodeWidget(el) {
        const whole = el.textContent || '';
        if (!/^\s*(?:(?:plain\s*text|text)\s*)?<AI_EDIT\s*>/i.test(whole) ||
            !/<\/AI_EDIT\s*>\s*$/i.test(whole)) return null;
        const tag = el.tagName.toLowerCase();
        const code = tag === 'code' ? el : el.querySelector('code');
        const pre = !code && (tag === 'pre' ? el : el.querySelector('pre'));
        const sourceNode = code || pre;
        if (!sourceNode) return null;
        const raw = sourceNode.textContent || '';
        if (!/^\s*<AI_EDIT\s*>[ \t]*\r?\n/i.test(raw) ||
            !/<\/AI_EDIT\s*>\s*$/i.test(raw)) return null;
        const start = whole.indexOf(raw);
        if (start < 0 || !/^\s*(?:(?:plain\s*text|text)\s*)?$/i.test(whole.slice(0, start)) ||
            whole.slice(start + raw.length).trim()) return null;
        return fenceSource(raw.replace(/\r\n?/g, '\n').trim(), 'text');
    }
    function inline(node) {
        if (!node) return '';
        if (node.nodeType === 3) return node.nodeValue.replace(/\u00a0/g, ' ').replace(/[ \t\n]+/g, ' ');
        if (node.nodeType !== 1) return '';
        const tag = node.tagName.toLowerCase();
        if (tag === 'br') return '\n';
        const editWidget = editCodeWidget(node);
        if (editWidget !== null) return '\n\n' + editWidget + '\n\n';
        const body = Array.from(node.childNodes).map(inline).join('');
        if (tag === 'strong' || tag === 'b') return body.trim() ? `**${body.trim()}**` : '';
        if (tag === 'em' || tag === 'i') return body.trim() ? `*${body.trim()}*` : '';
        if (tag === 's' || tag === 'del') return body.trim() ? `~~${body.trim()}~~` : '';
        if (tag === 'code' && node.parentElement?.tagName.toLowerCase() !== 'pre') {
            const run = '`'.repeat(Math.max(1, ...Array.from(text(node).matchAll(/`+/g), m => m[0].length + 1)));
            return run + text(node) + run;
        }
        if (tag === 'a') {
            const href = node.getAttribute('href') || '';
            // Avoid embedding arbitrary javascript/data URLs in terminal Markdown.
            if (/^https?:\/\//i.test(href) && body.trim()) return `[${body.trim()}](${href})`;
        }
        return body;
    }
    // A provider can render an unfenced edit proposal as one paragraph with
    // literal soft line breaks or <br> nodes. Ordinary Markdown serialization
    // collapses those text-node newlines, destroying the marker grammar.
    // Preserve literal text only for a complete, plain-text edit paragraph.
    // Never guess source that was already transformed into rich Markdown.
    function literalEditParagraph(el) {
        function literal(node) {
            if (node.nodeType === 3) return node.nodeValue;
            if (node.nodeType !== 1) return null;
            const tag = node.tagName.toLowerCase();
            if (tag === 'br') return '\n';
            if (tag !== 'p' && tag !== 'span') return null;
            const parts = Array.from(node.childNodes).map(literal);
            return parts.some(part => part === null) ? null : parts.join('');
        }
        const source = literal(el);
        if (source === null || !/^\s*<AI_EDIT>[ \t]*\r?\n/i.test(source) ||
            !/^[ \t]*<\/AI_EDIT>\s*$/im.test(source)) return null;
        return source.replace(/\r\n?/g, '\n');
    }
    function table(el) {
        const rows = Array.from(el.querySelectorAll('tr')).map(row =>
            Array.from(row.children).filter(cell => /^(TD|TH)$/.test(cell.tagName)).map(cell =>
                lines(inline(cell)).replace(/\|/g, '\\|').replace(/\n/g, ' ')
            )
        ).filter(row => row.length);
        if (!rows.length) return '';
        const width = Math.max(...rows.map(row => row.length));
        const padded = row => Array.from({length: width}, (_, i) => row[i] || '');
        const fmt = row => '| ' + padded(row).join(' | ') + ' |';
        const hasHead = !!el.querySelector('thead') || !!el.querySelector('tr th');
        const header = hasHead ? rows[0] : Array.from({length: width}, (_, i) => `Column ${i + 1}`);
        const data = hasHead ? rows.slice(1) : rows;
        return [fmt(header), fmt(Array(width).fill('---')), ...data.map(fmt)].join('\n');
    }
    function block(el, level = 0) {
        if (!el) return '';
        if (el.nodeType === 3) return lines(el.nodeValue || '');
        if (el.nodeType !== 1) return '';
        const tag = el.tagName.toLowerCase();
        const editWidget = editCodeWidget(el);
        if (editWidget !== null) return editWidget;
        if (tag === 'pre') {
            const code = el.querySelector('code');
            // Code blocks are raw source transport; do not normalize NBSPs,
            // tabs or trailing spaces as we do for ordinary prose.
            const source = (code || el).textContent.replace(/\r\n?/g, '\n').replace(/\n$/, '');
            const className = code?.getAttribute('class') || '';
            const lang = code?.getAttribute('data-language') || el.getAttribute('data-language') ||
                (className.match(/(?:language|lang)-([\w+#.-]+)/) || [])[1] || '';
            return fenceSource(source, lang);
        }
        if (tag === 'table') return table(el);
        if (/^h[1-6]$/.test(tag)) return '#'.repeat(Number(tag[1])) + ' ' + lines(inline(el));
        if (tag === 'hr') return '---';
        if (tag === 'ul' || tag === 'ol') {
            const start = Number(el.getAttribute('start') || 1);
            return Array.from(el.children).filter(item => item.tagName.toLowerCase() === 'li')
                .map((item, i) => {
                    const prefix = tag === 'ol' ? `${start + i}. ` : '- ';
                    const ind = '  '.repeat(level);
                    const chunks = [];
                    const nested = [];
                    for (const child of item.childNodes) {
                        if (child.nodeType === 1 && /^(UL|OL)$/.test(child.tagName)) nested.push(block(child, level + 1));
                        else if (child.nodeType === 1 && ['p', 'div'].includes(child.tagName.toLowerCase())) chunks.push(lines(inline(child)));
                        else chunks.push(inline(child));
                    }
                    const body = lines(chunks.join(' '));
                    return `${ind}${prefix}${body}` + (nested.length ? '\n' + nested.join('\n') : '');
                }).join('\n');
        }
        if (tag === 'blockquote') {
            const body = lines(children(el));
            return body.split('\n').map(line => '> ' + line).join('\n');
        }
        if (tag === 'p') {
            const code = el.querySelector('code');
            if (code && editCodeWidget(code) !== null) return inline(el).trim();
            return literalEditParagraph(el) ?? lines(inline(el));
        }
        if (tag === 'br') return '\n';
        if (inlineTags.has(tag)) return inline(el);
        return children(el);
    }
    function children(el) {
        const parts = [];
        let inlinePart = '';
        const flush = () => { if (inlinePart.trim()) parts.push(lines(inlinePart)); inlinePart = ''; };
        for (const child of el.childNodes) {
            if (child.nodeType === 3) { inlinePart += child.nodeValue || ''; continue; }
            if (child.nodeType !== 1) continue;
            const tag = child.tagName.toLowerCase();
            const editWidget = editCodeWidget(child);
            if (editWidget !== null) { flush(); parts.push(editWidget); continue; }
            if (inlineTags.has(tag)) { inlinePart += inline(child); continue; }
            if (tag === 'br') { inlinePart += '\n'; continue; }
            flush();
            const result = block(child);
            if (result.trim()) parts.push(result.trim());
        }
        flush();
        return parts.join('\n\n');
    }
    // Do not strip spaces before interior newlines: fenced source and edit
    // anchors may rely on precisely those characters.
    return block(clone).trim();
}"""
