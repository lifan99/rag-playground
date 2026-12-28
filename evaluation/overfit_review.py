"""Check a proposed holdout against development data before looking at answers.

The output contains only counts and holdout line numbers. Similarity is a
review signal, not an assessment of whether a change generalizes.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import unicodedata


def clean(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('expected nonempty text')
    return unicodedata.normalize('NFKC', value).strip().casefold()


def read_cases(path):
    identifiers = set()
    with path.open(encoding='utf-8-sig') as source:
        for number, line in enumerate(source, 1):
            try:
                row = json.loads(line)
                ident = clean(row['id'])
                if ident in identifiers:
                    raise ValueError('duplicate id')
                identifiers.add(ident)
                if not isinstance(row['families'], list) or not row['families']:
                    raise ValueError('missing source family')
                families = {clean(family) for family in row['families']}
                seen = row.get('seen', False)
                if not isinstance(seen, bool):
                    raise ValueError('invalid exposure flag')
                yield number, ident, families, clean(row['template']), clean(row['question']), seen
            except (ValueError, TypeError, KeyError):
                raise ValueError(f'{path.name} line {number}: malformed case or duplicate id') from None
    if not identifiers:
        raise ValueError(f'{path.name}: no cases')


def signatures(text):
    # Retain symbols and punctuation for the exact check. A separate signal
    # catches renamed identifiers and changed numbers, including full-width input.
    question = ''.join(text.split())
    masked = re.sub(r'[a-z0-9]+(?:[-_./:][a-z0-9]+)*',
                    lambda m: '◇' if any(c.isdigit() for c in m[0]) else m[0], text)
    pattern = ''.join(c for c in masked if c.isalnum() or c == '◇')
    grams = {question[i:i + 3] for i in range(len(question) - 2)}
    return question, pattern, grams


def audit(development, holdout):
    ids, groups, templates, texts, patterns = set(), set(), set(), set(), set()
    posting = defaultdict(list)
    sizes = {}
    for n, ident, families, template, text, _ in read_cases(development):
        ids.add(ident)
        groups.update(families)
        templates.add(template)
        question, pattern, grams = signatures(text)
        texts.add(question)
        if pattern:
            patterns.add(pattern)
        sizes[n] = len(grams)
        for gram in grams:
            posting[gram].append(n)

    counts, flags = Counter(), []
    total = 0
    for total, ident, families, template, text, seen in read_cases(holdout):
        reasons = []
        for name, shared in [('seen', seen), ('id', ident in ids),
                             ('family', not groups.isdisjoint(families)), ('template', template in templates)]:
            if shared:
                reasons.append(name)
        question, pattern, grams = signatures(text)
        if question in texts:
            reasons.append('question')
        elif pattern in patterns:
            reasons.append('pattern')
        else:
            # Jaccard similarity on character trigrams, using an inverted index.
            overlap = Counter(n for gram in grams for n in posting.get(gram, ()))
            if any(common / (sizes[n] + len(grams) - common) >= 0.8 for n, common in overlap.items()):
                reasons.append('similar')
        if reasons:
            flags.append({'line': total, 'reasons': reasons})
            counts.update(reasons)
    return {'development': len(ids), 'holdout': total, 'flagged': len(flags),
            'counts': dict(counts), 'review': flags}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('development', type=Path)
    parser.add_argument('holdout', type=Path)
    args = parser.parse_args()
    try:
        report = audit(args.development, args.holdout)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))
    return int(bool(report['flagged']))


if __name__ == '__main__':
    raise SystemExit(main())
