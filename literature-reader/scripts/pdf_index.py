#!/usr/bin/env python3
"""Read-only PDF scanning; bounded stdout, persistent local SQLite cache."""
import argparse, hashlib, json, re, sqlite3, sys
from pathlib import Path

def digest(p):
    h = hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()

def emit(x):
    print(json.dumps(x, ensure_ascii=False, indent=2))

def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument('--db', required=True, type=Path)
    sub = a.add_subparsers(dest='command', required=True)
    s = sub.add_parser('scan'); s.add_argument('paths', nargs='+', type=Path)
    q = sub.add_parser('search'); q.add_argument('terms', nargs='+'); q.add_argument('--limit', type=int, default=8)
    r = sub.add_parser('read'); r.add_argument('paper_id'); r.add_argument('--pages', required=True); r.add_argument('--max-chars', type=int, default=6500); r.add_argument('--offset', type=int, default=0)
    args = a.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(args.db) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS papers(id TEXT PRIMARY KEY, sha TEXT UNIQUE, title TEXT, n INTEGER, blank INTEGER);
        CREATE TABLE IF NOT EXISTS pages(id TEXT, n INTEGER, content TEXT, PRIMARY KEY(id,n));
        CREATE TABLE IF NOT EXISTS locations(path TEXT PRIMARY KEY, id TEXT, active INTEGER);
        """)
        if args.command == 'scan':
            import fitz
            paths = set()
            for root in args.paths:
                if root.is_dir(): paths.update(p.resolve() for p in root.rglob('*') if p.is_file() and p.suffix.lower()=='.pdf')
                elif root.is_file(): paths.add(root.resolve())
                else: a.error(f'Path unavailable: {root}')
            # Each scan defines the active scope; previously indexed papers remain cached.
            db.execute('UPDATE locations SET active=0')
            stats = dict(files=len(paths), extracted=0, reused=0, text_poor=0, errors=[])
            for p in sorted(paths):
                try:
                    sha = digest(p); pid = 'P-'+sha[:16]
                    old = db.execute('SELECT id,blank,n FROM papers WHERE sha=?',(sha,)).fetchone()
                    if old:
                        pid, blank, n = old; stats['reused'] += 1
                    else:
                        with fitz.open(p) as doc:
                            if not doc.is_pdf or doc.needs_pass: raise ValueError('not readable PDF')
                            texts = [page.get_text(sort=True) for page in doc]
                            n=len(texts); blank=sum(len(t.strip())<30 for t in texts)
                            title=(doc.metadata or {}).get('title') or p.name
                            if n==0: raise ValueError('empty PDF')
                        with db:
                            db.execute('INSERT INTO papers VALUES(?,?,?,?,?)',(pid,sha,title,n,blank))
                            db.executemany('INSERT INTO pages VALUES(?,?,?)',((pid,i,t) for i,t in enumerate(texts,1)))
                        stats['extracted'] += 1
                    stats['text_poor'] += int(blank>0)
                    db.execute('INSERT OR REPLACE INTO locations VALUES(?,?,1)',(str(p),pid))
                except Exception as e:
                    stats['errors'].append({'file':str(p),'error':str(e)})
            errors=stats['errors']; stats['error_count']=len(errors); stats['errors']=errors[:15]; emit(stats)
        elif args.command == 'search':
            terms=list(dict.fromkeys(t.casefold().strip() for t in args.terms if t.strip()))
            if not terms: a.error('Provide nonempty terms')
            lim=max(1,min(args.limit,30)); results=[]
            for pid,n,content,title,path in db.execute("""SELECT g.id,g.n,g.content,p.title,l.path FROM pages g JOIN papers p ON p.id=g.id JOIN (SELECT id,MIN(path) path FROM locations WHERE active=1 GROUP BY id) l ON l.id=g.id"""):
                folded=content.casefold(); counts=[folded.count(t) for t in terms]
                if not any(counts): continue
                score=sum(bool(c) for c in counts)*10+sum(min(c,5) for c in counts)
                pos=min(folded.find(t) for t,c in zip(terms,counts) if c)
                results.append((score,pid,n,title,path,content[max(0,pos-140):pos+340]))
            results.sort(key=lambda x:(-x[0],x[1],x[2]))
            emit({'matched_pages':len(results),'hits':[dict(score=s,id=i,page=n,title=t,path=p,snippet=c) for s,i,n,t,p,c in results[:lim]]})
        else:
            ids=set()
            for segment in args.pages.split(','):
                m=re.fullmatch(r'(\d+)(?:-(\d+))?',segment.strip())
                if not m: a.error('Pages must be 1,3-5 etc.')
                start,end=int(m[1]),int(m[2] or m[1])
                if start<1 or end<start or end-start>50: a.error('Invalid or oversized page range')
                ids.update(range(start,end+1))
            if len(ids)>50: a.error('At most 50 pages per call')
            paper=db.execute('SELECT title,n,blank FROM papers WHERE id=?',(args.paper_id,)).fetchone()
            if not paper: a.error('Paper ID not indexed')
            if max(ids)>paper[1]: a.error('Page exceeds page count')
            parts=[]
            for n,content in db.execute('SELECT n,content FROM pages WHERE id=? ORDER BY n',(args.paper_id,)):
                if n in ids: parts.append(f'\n--- PDF page {n} ---\n{content}')
            joined=''.join(parts); offset=max(0,args.offset); cap=max(1,min(args.max_chars,20000)); end=offset+cap
            emit(dict(id=args.paper_id,title=paper[0],page_count=paper[1],text_poor_pages=paper[2],text=joined[offset:end],offset=offset,next_offset=end if end<len(joined) else None,active_paths=[p[0] for p in db.execute('SELECT path FROM locations WHERE id=? AND active=1',(args.paper_id,))]))

if __name__ == '__main__': main()
