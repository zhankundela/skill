"""Run with Python 3.10+, Playwright, Chrome and pdftotext."""
import re, sys, os, unicodedata
from pathlib import Path
from urllib.parse import unquote
def parse(raw):
    s=unicodedata.normalize("NFKC",raw)
    s="".join(c for c in s if unicodedata.category(c)!="Cf").strip()
    if not s: return None
    s=re.sub(r"(?i)https?://(?:dx\.)?doi\.org/([^\s?#]+)(?:[?#][^\s]*)?",lambda m:unquote(m[1]),s)
    s=re.sub(r"\s*/\s*","/",s)
    matches=re.findall(r"""(?i)(?<![0-9])10[.][0-9]{4,9}/[^\s"'“”‘’\[\]【】。，]+""",s)
    if len(matches)!=1: return None
    d=matches[0].rstrip(".,，。:;")
    for a,b in [('(',')'),('<','>'),('{','}')]:
        while d.endswith(b) and d.count(b)>d.count(a): d=d[:-1]
    return d if re.search(r'/.*[a-zA-Z0-9]',d) else None


def valid(p):
    with p.open("rb") as f:
        head=f.read(1024)
        f.seek(max(0,p.stat().st_size-4096))
        return b"%PDF-" in head and b"%%EOF" in f.read()


from pathlib import Path
from tempfile import NamedTemporaryFile


def save_pdf(data,dest):
    if not data.startswith(b"%PDF-"): return False
    dest.parent.mkdir(exist_ok=True,parents=True)
    with NamedTemporaryFile(dir=dest.parent,delete=False,suffix=".part") as f:
        tmp=Path(f.name)
        f.write(data)
    try:
        if not valid(tmp): return False
        if dest.exists(): raise FileExistsError(dest)
        tmp.rename(dest)
        return True
    finally:
        tmp.unlink(missing_ok=True)

def capture(c):
    from urllib.parse import urlsplit
    responses=[]
    def record(r):
        if r.status in (200,206) and ('application/pdf' in r.headers.get('content-type','').lower() or urlsplit(r.url).path.lower().endswith('.pdf')):
            responses.append(r)
    c.on('response',record)
    return responses
from urllib.parse import urlsplit,urljoin

def links(page, responses):
    candidates=[]
    for f in page.frames:
        if f==page.main_frame or f.url.startswith("chrome-extension:"):
            continue
        if urlsplit(f.url).path.lower().endswith(".pdf"):
            candidates.append(f.url)
    for tag,attr in [('embed','src'),('object','data'),('iframe','src')]:
        for el in page.locator(tag).all()[:6]:
            u=el.get_attribute(attr,timeout=500)
            if u and (tag!='iframe' or '.pdf' in u.lower() or el.get_attribute('type',timeout=500)=='application/pdf'):
                candidates.append(urljoin(page.url,u))
    candidates.extend(r.url for r in responses)
    return list(dict.fromkeys(u.split('#')[0] for u in candidates if u.startswith('https://')))

def fetch(ctx,url,dest):
    r=ctx.request.get(url,timeout=15000)
    try:
        print("文件响应",r.status,r.headers.get("content-type",""),flush=True)
        return r.status==200 and save_pdf(r.body(),dest)
    finally:
        r.dispose()



def worker(doi, TARGET):
    from playwright.sync_api import sync_playwright,Error
    files=[]
    with sync_playwright() as p:
        b=p.chromium.launch(channel="chrome",headless=False)
        c=b.new_context(accept_downloads=True)
        files=[]
        c.on("page",lambda tab: tab.on("download",files.append))
        t=c.new_page()
        dest=TARGET/(re.sub(r'[^A-Za-z0-9._-]','_',doi)+'.pdf')
        dest.parent.mkdir(exist_ok=True,parents=True)
        if dest.exists():sys.exit("已有同名文件，未覆盖")

        responses=capture(c)
        try:
            t.goto("https://sci-hub.usualwant.com/",wait_until="domcontentloaded",timeout=18000)
            box=t.locator('input[placeholder*="DOI" i]:visible').first
            box.fill(doi,timeout=6000)
            box.press("Enter",timeout=10000,no_wait_after=True)

            print("正在检查嵌入式 PDF，最多尝试两个文件地址…",flush=True)
            tried=set()
            for i in range(40):
                t.wait_for_timeout(500)
                if files or len(tried)>=2: break
                if i%4: continue
                try:
                    urls=links(t,responses)
                except Error:
                    continue
                for u in urls:
                    if u in tried or len(tried)>=2: continue
                    tried.add(u)
                    print("找到候选文件，尝试获取完整 PDF（限时 15 秒）",flush=True)
                    try:
                        if fetch(c,u,dest):
                            print("已保存，PDF 格式检查通过",dest)
                            sys.exit(0)
                    except Error as e:
                        print("获取失败",type(e).__name__)
        except Error as e:
            print(str(e).splitlines()[0])

        if files:
            if save_pdf(Path(files[-1].path()).read_bytes(),dest):return
        sys.exit("未获取完整 PDF")

import subprocess,shutil,tempfile
from pathlib import Path

def entries(text):
    if re.search(r'(?m)^TY  -',text):
        for rec in re.split(r'(?m)^ER  -.*$',text):
            if not rec.strip():continue
            tags=dict(re.findall(r'(?m)^([A-Z0-9]{2})  - *(.*)$',rec))
            title=tags.get('TI') or tags.get('T1') or '无题名'
            raw=tags.get('DO') or tags.get('UR') or ''
            yield title,parse(raw) if raw.strip() else None
    else:
        for line in text.splitlines():
            if line.strip():yield line.strip(),parse(line)

def verify(path,doi):
    if not valid(path):return 'PDF 格式异常'
    exe=shutil.which('pdftotext')
    if not exe:return '缺少 pdftotext，无法核对 DOI'
    r=subprocess.run([exe,'-f','1','-l','2','-enc','UTF-8',str(path),'-'],capture_output=True,timeout=18)
    txt=r.stdout.decode('utf8','replace').casefold()
    if r.returncode or not re.search(re.escape(doi.casefold())+r'(?![a-z0-9_/-]|[.][a-z0-9])',txt):
        return '前两页未匹配 DOI，需人工核验'
    return ''

def one(dest,doi):
    filename=re.sub(r'[^A-Za-z0-9._-]','_',doi)+'.pdf'
    out=dest/filename
    if out.exists():
        err=verify(out,doi)
        return ('未成功','已有同名文件，'+err) if err else ('已有',filename)
    with tempfile.TemporaryDirectory(prefix='paper_') as tmp:
        env=dict(os.environ,PYTHONIOENCODING='utf-8')
        proc=subprocess.run([sys.executable,'-B',str(Path(__file__).resolve()),'--worker',doi,tmp],env=env,capture_output=True,timeout=105)
        path=Path(tmp)/filename
        if not path.is_file():
            msg=proc.stderr.decode('utf8','replace')
            if 'WinError 5' in msg:return '未成功','执行环境拒绝启动浏览器'
            return '未成功','未获取 PDF，可能需要人工操作'
        err=verify(path,doi)
        if err:return '未成功',err
        with tempfile.NamedTemporaryFile(dir=dest,delete=False,suffix='.part') as f:
            part=Path(f.name)
        try:
            shutil.copyfile(path,part)
            if out.exists():return '未成功','目标文件已存在，未覆盖'
            os.link(part,out)
        finally:part.unlink(missing_ok=True)
        return '成功',filename

def run(items,dest,report):
    results={k:[] for k in ('成功','未成功','已有','重复')}
    seen=set()
    stop=None
    for title,doi in items:
        label=title if not doi or doi in title else title+' | '+doi
        try:
            if not doi:status,msg='未成功','缺少有效的唯一 DOI'
            elif doi.casefold() in seen:status,msg='重复','本批重复条目'
            elif stop:status,msg='未成功',stop
            else:
                seen.add(doi.casefold())
                print('正在处理',doi,flush=True)
                status,msg=one(dest,doi)
                if msg=='执行环境拒绝启动浏览器':stop=msg
        except subprocess.TimeoutExpired:status,msg='未成功','超时'
        except OSError as e:status,msg='未成功',str(e)
        results[status].append(label+' | '+msg)
        body='目录 '+str(dest)+'\n'
        for key,rows in results.items():
            body+='\n'+key+'（'+str(len(rows))+'）\n'+'\n'.join(rows)+'\n'
        report.write_text(body,encoding='utf-8-sig')
    print(report.read_text(encoding='utf-8-sig'))
    print('清单',report)
    return results


if __name__=='__main__':
    if len(sys.argv)==4 and sys.argv[1]=='--worker':
        worker(sys.argv[2],Path(sys.argv[3]))
    else:
        if len(sys.argv)!=4:sys.exit('download.py INPUT DEST REPORT')
        src,dest,report=map(Path,sys.argv[1:])
        if not dest.is_dir() or not report.parent.is_dir():sys.exit('请选择已有目录')
        items=list(entries(src.read_text(encoding='utf-8-sig')))
        if not items:sys.exit('没有条目')
        report.touch(exist_ok=False)
        run(items,dest,report)
