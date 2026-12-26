import os, re, csv, io, json, time, socket, ipaddress, sqlite3, asyncio, uuid, hmac, xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urldefrag
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, urljoin, quote
from urllib.robotparser import RobotFileParser
import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse

BOT_TOKEN=os.getenv('BOT_TOKEN','').strip()
WEBHOOK_SECRET=os.getenv('WEBHOOK_SECRET','').strip()
SETUP_KEY=os.getenv('SETUP_KEY','').strip()
API_KEY=os.getenv('API_KEY','').strip()
DATABASE=os.getenv('DATABASE_PATH','/tmp/sweet_bulk_index_bot.db')
NORMAL_UA='SweetBulkIndexBot/5.2 (+respectful respectful URL discovery and monitoring; contact: admin)'
GOOGLEBOT_UA='Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)'
app=FastAPI(title='Sweet Bulk Index Bot 5.2 - REST API + Telegram + Discovery Booster')

# ---------- database ----------
def db():
    c=sqlite3.connect(DATABASE, timeout=30)
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('''CREATE TABLE IF NOT EXISTS urls(
      id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, url TEXT NOT NULL,
      status TEXT DEFAULT 'queued', http_code INTEGER, checked_at TEXT, robots TEXT,
      noindex TEXT, canonical TEXT, google_status TEXT DEFAULT 'unknown', source TEXT DEFAULT 'manual',
      title TEXT, last_error TEXT, auto_monitor INTEGER DEFAULT 0, monitor_attempts INTEGER DEFAULT 0, next_check_at TEXT, UNIQUE(chat_id,url))''')
    c.execute('''CREATE TABLE IF NOT EXISTS api_batches(
      batch_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, total INTEGER NOT NULL, status TEXT DEFAULT 'queued')''')
    c.execute('''CREATE TABLE IF NOT EXISTS api_urls(
      id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, url TEXT NOT NULL,
      status TEXT DEFAULT 'queued', http_code INTEGER, checked_at TEXT, robots TEXT,
      noindex TEXT, canonical TEXT, title TEXT, error TEXT, auto_monitor INTEGER DEFAULT 0,
      monitor_attempts INTEGER DEFAULT 0, next_check_at TEXT, UNIQUE(batch_id,url))''')
    c.execute('''CREATE TABLE IF NOT EXISTS sources(
      id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, source_url TEXT NOT NULL,
      source_type TEXT NOT NULL, last_run TEXT, last_result TEXT, UNIQUE(chat_id,source_url))''')
    cols={r[1] for r in c.execute('PRAGMA table_info(urls)').fetchall()}
    additions={'source':"TEXT DEFAULT 'manual'",'title':'TEXT','last_error':'TEXT','auto_monitor':'INTEGER DEFAULT 0','monitor_attempts':'INTEGER DEFAULT 0','next_check_at':'TEXT'}
    for k,v in additions.items():
        if k not in cols: c.execute(f'ALTER TABLE urls ADD COLUMN {k} {v}')
    api_cols={r[1] for r in c.execute('PRAGMA table_info(api_urls)').fetchall()}
    for k,v in {'auto_monitor':'INTEGER DEFAULT 0','monitor_attempts':'INTEGER DEFAULT 0','next_check_at':'TEXT'}.items():
        if k not in api_cols: c.execute(f'ALTER TABLE api_urls ADD COLUMN {k} {v}')
    c.commit(); return c

def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')

# ---------- URL safety ----------
def safe_public_url(value):
    try:
        p=urlparse(value.strip())
        if p.scheme not in ('http','https') or not p.hostname or p.username or p.password: return False
        if p.port and not (1 <= p.port <= 65535): return False
        infos=socket.getaddrinfo(p.hostname,p.port or (443 if p.scheme=='https' else 80),type=socket.SOCK_STREAM)
        return bool(infos) and all(ipaddress.ip_address(x[4][0]).is_global for x in infos)
    except Exception: return False

async def fetch(url, ua=NORMAL_UA, max_bytes=2_000_000):
    if not safe_public_url(url): raise ValueError('URL invalid or resolves to a non-public address')
    # Re-check each redirect target to reduce SSRF risk.
    async with httpx.AsyncClient(timeout=18, follow_redirects=False, headers={'User-Agent':ua}) as client:
        current=url
        for _ in range(5):
            if not safe_public_url(current): raise ValueError('Unsafe redirect target')
            r=await client.get(current)
            if r.status_code in (301,302,303,307,308) and r.headers.get('location'):
                current=urljoin(current,r.headers['location']); continue
            body=r.content[:max_bytes]
            return r.status_code, r.headers, body, str(r.url)
    raise ValueError('Too many redirects')

# ---------- inspection ----------
async def robots_check(url):
    p=urlparse(url); robots_url=f'{p.scheme}://{p.netloc}/robots.txt'
    try:
        code,headers,body,final=await fetch(robots_url,max_bytes=500_000)
        if code==404: return 'ALLOWED', []
        if code!=200: return f'UNKNOWN (HTTP {code})', []
        txt=body.decode('utf-8','replace'); parser=RobotFileParser(); parser.set_url(robots_url); parser.parse(txt.splitlines())
        allowed=parser.can_fetch('Googlebot',url)
        maps=[]
        for line in txt.splitlines():
            if line.strip().lower().startswith('sitemap:'):
                s=line.split(':',1)[1].strip()
                if s.startswith(('http://','https://')): maps.append(s)
        return ('ALLOWED' if allowed else 'DISALLOWED'),maps
    except Exception as e: return f'UNKNOWN ({type(e).__name__})',[]

async def inspect(url, ua=NORMAL_UA):
    result={'code':None,'robots':'UNKNOWN','noindex':'UNKNOWN','canonical':'not found','title':'','error':''}
    if not safe_public_url(url): result['error']='Invalid or non-public URL'; return result
    result['robots'],_ = await robots_check(url)
    try:
        code,h,b,final=await fetch(url,ua,max_bytes=1_500_000); result['code']=code
        html=b.decode('utf-8','replace'); result['final_url']=final
        xr=h.get('x-robots-tag','')
        if re.search(r'\bnoindex\b',xr,re.I): result['noindex']='NOINDEX in X-Robots-Tag'
        elif re.search(r'<meta\b(?=[^>]*\bname\s*=\s*["\'](?:robots|googlebot)["\'])(?=[^>]*\bcontent\s*=\s*["\'][^"\']*noindex)[^>]*>',html,re.I): result['noindex']='NOINDEX in meta tag'
        else: result['noindex']='No noindex found in scanned HTML'
        m=re.search(r'<link\b(?=[^>]*\brel\s*=\s*["\']canonical["\'])[^>]*>',html,re.I)
        if m:
            hrf=re.search(r'\bhref\s*=\s*["\']([^"\']+)',m.group(0),re.I)
            if hrf: result['canonical']=urljoin(final,hrf.group(1))
        t=re.search(r'<title[^>]*>(.*?)</title>',html,re.I|re.S)
        if t: result['title']=re.sub(r'\s+',' ',re.sub(r'<[^>]+>','',t.group(1))).strip()[:250]
    except Exception as e: result['error']=f'{type(e).__name__}: {str(e)[:160]}'
    return result

def save_result(chat_id,url,r):
    c=db(); c.execute('''UPDATE urls SET status=?,http_code=?,checked_at=?,robots=?,noindex=?,canonical=?,title=?,last_error=? WHERE chat_id=? AND url=?''',
      ('checked' if r['code'] is not None else 'error',r['code'],now(),r['robots'],r['noindex'],r['canonical'],r['title'],r['error'],chat_id,url)); c.commit(); c.close()

def add_urls(chat_id, urls, source='manual'):
    c=db(); added=skipped=0
    for raw in urls[:500]:
        u=raw.strip().strip('<>')
        if not u or not safe_public_url(u): skipped+=1; continue
        try: c.execute('INSERT INTO urls(chat_id,url,source) VALUES(?,?,?)',(chat_id,u,source)); added+=1
        except sqlite3.IntegrityError: skipped+=1
    c.commit(); c.close(); return added,skipped

# ---------- sitemap / RSS discovery ----------
def parse_xml_urls(content, base_url):
    found=[]
    try:
        root=ET.fromstring(content)
        for el in root.iter():
            tag=el.tag.rsplit('}',1)[-1].lower()
            if tag=='loc' and el.text:
                u=el.text.strip()
                if u.startswith(('http://','https://')): found.append(u)
            elif tag=='link' and el.text and el.text.strip().startswith(('http://','https://')):
                found.append(el.text.strip())
            if tag=='link' and el.attrib.get('href','').startswith(('http://','https://')):
                found.append(el.attrib['href'].strip())
    except ET.ParseError: pass
    # RSS/Atom can include links as attributes; duplicates removed in order.
    return list(dict.fromkeys(found))

async def discover_source(chat_id, source_url, source_type):
    code,h,b,final=await fetch(source_url,max_bytes=4_000_000)
    if code!=200: return [],f'HTTP {code}'
    urls=parse_xml_urls(b,final)
    # Sitemap index: recursively inspect up to 10 child sitemaps, one level.
    if source_type=='sitemap' and urls:
        expanded=[]
        for child in urls[:10]:
            try:
                cc,hh,bb,ff=await fetch(child,max_bytes=4_000_000)
                if cc==200: expanded.extend(parse_xml_urls(bb,ff))
            except Exception: continue
        if expanded: urls=expanded
    page_urls=[u for u in urls if u.startswith(('http://','https://'))]
    return page_urls[:5000],f'HTTP {code}; found {len(page_urls)} links'

async def register_source(chat_id,url,kind):
    if kind not in ('sitemap','rss'): raise ValueError('Source type must be sitemap or rss')
    if not safe_public_url(url): raise ValueError('Invalid or non-public source URL')
    c=db()
    try: c.execute('INSERT INTO sources(chat_id,source_url,source_type) VALUES(?,?,?)',(chat_id,url,kind))
    except sqlite3.IntegrityError: pass
    c.commit(); c.close()
    found,note=await discover_source(chat_id,url,kind)
    added,skipped=add_urls(chat_id,found,kind)
    c=db(); c.execute('UPDATE sources SET last_run=?,last_result=? WHERE chat_id=? AND source_url=?',(now(),note,chat_id,url)); c.commit(); c.close()
    return len(found),added,skipped,note

# ---------- respectful on-page link discovery booster ----------
class AnchorCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links=[]
        self.page_nofollow=False
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag.lower()=='meta' and a.get('name','').lower() in ('robots','sweetbulkindexbot'):
            if 'nofollow' in a.get('content','').lower(): self.page_nofollow=True
        if tag.lower()=='a' and a.get('href'):
            rel={x.lower() for x in a.get('rel','').split()}
            if 'nofollow' not in rel and 'ugc' not in rel and 'sponsored' not in rel:
                self.links.append(a['href'])

async def crawler_can_fetch(url):
    """Check robots.txt for this bot's honest User-Agent before fetching a page."""
    p=urlparse(url); robots_url=f'{p.scheme}://{p.netloc}/robots.txt'
    try:
        code,headers,body,final=await fetch(robots_url,max_bytes=500_000)
        if code==404: return True, 'robots.txt not found; no crawl restriction declared'
        if code!=200: return False, f'Cannot verify robots.txt (HTTP {code}); skipped'
        parser=RobotFileParser(); parser.set_url(robots_url)
        parser.parse(body.decode('utf-8','replace').splitlines())
        return parser.can_fetch(NORMAL_UA,url), 'robots.txt checked for SweetBulkIndexBot'
    except Exception as e:
        return False, f'robots.txt check failed ({type(e).__name__}); skipped'

async def discover_page_links(source_url, limit=100):
    """Collect same-origin, non-nofollow links from a page after robots check."""
    allowed, reason=await crawler_can_fetch(source_url)
    if not allowed: return [], reason
    code,headers,body,final=await fetch(source_url,max_bytes=2_000_000)
    if code!=200: return [], f'Source page returned HTTP {code}'
    ctype=headers.get('content-type','').lower()
    if 'html' not in ctype and not body.lstrip().lower().startswith((b'<!doctype html',b'<html')):
        return [], 'Source is not an HTML page'
    parser=AnchorCollector()
    parser.feed(body.decode('utf-8','replace'))
    if parser.page_nofollow: return [], 'Page-level nofollow found; link discovery skipped'
    base=urlparse(final); origin=(base.scheme.lower(),base.netloc.lower())
    found=[]
    for href in parser.links:
        candidate,_=urldefrag(urljoin(final,href.strip()))
        cp=urlparse(candidate)
        if cp.scheme not in ('http','https') or (cp.scheme.lower(),cp.netloc.lower())!=origin:
            continue
        if re.search(r'\.(?:jpg|jpeg|png|gif|webp|svg|pdf|zip|mp4|mp3|css|js|ico|woff2?)(?:$|\?)',cp.path,re.I):
            continue
        if candidate==final or not safe_public_url(candidate):
            continue
        found.append(candidate)
        if len(found)>=max(1,min(int(limit),100)):
            break
    return list(dict.fromkeys(found)), f'HTTP {code}; same-site links discovered: {len(set(found))}; {reason}'

# ---------- REST API ----------
def api_authorized(request: Request):
    if not API_KEY:
        raise HTTPException(503, 'API_KEY is not configured on the server')
    supplied=request.headers.get('Authorization','')
    token=supplied[7:].strip() if supplied.lower().startswith('bearer ') else request.headers.get('X-API-Key','')
    if not hmac.compare_digest(token, API_KEY):
        raise HTTPException(401, 'Invalid API key')

def api_batch_summary(batch_id):
    c=db()
    batch=c.execute('SELECT batch_id,created_at,total,status FROM api_batches WHERE batch_id=?',(batch_id,)).fetchone()
    if not batch:
        c.close(); return None
    counts=dict(c.execute('SELECT status,COUNT(*) FROM api_urls WHERE batch_id=? GROUP BY status',(batch_id,)).fetchall())
    c.close()
    return {'batch_id':batch[0],'created_at':batch[1],'total':batch[2],'status':batch[3],
            'queued':counts.get('queued',0),'checked':counts.get('checked',0),'error':counts.get('error',0)}

@app.post('/api/v1/submit')
async def api_submit(request: Request):
    api_authorized(request)
    try: data=await request.json()
    except Exception: raise HTTPException(400,'Request body must be JSON')
    urls=data.get('urls') if isinstance(data,dict) else None
    auto_monitor=bool(data.get('auto_monitor',False)) if isinstance(data,dict) else False
    if not isinstance(urls,list) or not urls: raise HTTPException(400,'Send JSON: {"urls":["https://example.com/page"]}')
    if len(urls)>500: raise HTTPException(400,'Maximum 500 URLs per batch')
    batch_id=uuid.uuid4().hex[:16]
    accepted=[]; rejected=[]
    for raw in urls:
        if not isinstance(raw,str) or not safe_public_url(raw): rejected.append(str(raw)[:300]); continue
        accepted.append(raw.strip())
    c=db(); c.execute('INSERT INTO api_batches(batch_id,created_at,total,status) VALUES(?,?,?,?)',(batch_id,now(),len(accepted),'queued'))
    for u in dict.fromkeys(accepted): c.execute('INSERT OR IGNORE INTO api_urls(batch_id,url,auto_monitor,next_check_at) VALUES(?,?,?,?)',(batch_id,u,1 if auto_monitor else 0,(datetime.now(timezone.utc)+timedelta(hours=6)).isoformat(timespec='seconds') if auto_monitor else None))
    actual=c.execute('SELECT COUNT(*) FROM api_urls WHERE batch_id=?',(batch_id,)).fetchone()[0]
    c.execute('UPDATE api_batches SET total=? WHERE batch_id=?',(actual,batch_id)); c.commit(); c.close()
    return {'ok':True,'batch_id':batch_id,'accepted':actual,'rejected_count':len(rejected),'status':'queued',
            'status_url':f'/api/v1/status/{batch_id}','auto_monitor':auto_monitor,'note':'Queued for readiness checks. If auto_monitor=true, rechecks run every 6 hours for up to 7 days; Google indexing is not guaranteed.'}

@app.post('/api/v1/boost')
async def api_boost(request: Request):
    """Discover same-site links from submitted public pages; this does not submit to Google."""
    api_authorized(request)
    try: data=await request.json()
    except Exception: raise HTTPException(400,'Request body must be JSON')
    sources=data.get('source_urls') if isinstance(data,dict) else None
    max_links=data.get('max_links',100) if isinstance(data,dict) else 100
    auto_monitor=bool(data.get('auto_monitor',False)) if isinstance(data,dict) else False
    if not isinstance(sources,list) or not sources: raise HTTPException(400,'Send JSON: {"source_urls":["https://example.com/page"]}')
    if len(sources)>20: raise HTTPException(400,'Maximum 20 source pages per boost request')
    try: max_links=max(1,min(int(max_links),100))
    except Exception: raise HTTPException(400,'max_links must be an integer from 1 to 100')
    discovered=[]; source_reports=[]
    for source in sources:
        if not isinstance(source,str) or not safe_public_url(source):
            source_reports.append({'source':str(source)[:300],'found':0,'note':'Invalid or non-public URL'}); continue
        try:
            links,note=await discover_page_links(source,max_links)
            discovered.extend(links)
            source_reports.append({'source':source,'found':len(links),'note':note})
        except Exception as e:
            source_reports.append({'source':source,'found':0,'note':f'{type(e).__name__}: {str(e)[:140]}'})
    discovered=list(dict.fromkeys(discovered))[:500]
    batch_id=uuid.uuid4().hex[:16]
    c=db(); c.execute('INSERT INTO api_batches(batch_id,created_at,total,status) VALUES(?,?,?,?)',(batch_id,now(),len(discovered),'queued'))
    next_at=(datetime.now(timezone.utc)+timedelta(hours=6)).isoformat(timespec='seconds') if auto_monitor else None
    for u in discovered:
        c.execute('INSERT OR IGNORE INTO api_urls(batch_id,url,auto_monitor,next_check_at) VALUES(?,?,?,?)',(batch_id,u,1 if auto_monitor else 0,next_at))
    actual=c.execute('SELECT COUNT(*) FROM api_urls WHERE batch_id=?',(batch_id,)).fetchone()[0]
    c.execute('UPDATE api_batches SET total=? WHERE batch_id=?',(actual,batch_id)); c.commit(); c.close()
    return {'ok':True,'batch_id':batch_id,'discovered':actual,'source_reports':source_reports,
            'status_url':f'/api/v1/status/{batch_id}','results_url':f'/api/v1/results/{batch_id}',
            'auto_monitor':auto_monitor,
            'note':'Same-origin links only; robots.txt and nofollow are respected. This discovers links and checks readiness; it does not submit URLs to Google or guarantee indexing.'}

@app.get('/api/v1/status/{batch_id}')
async def api_status(batch_id: str, request: Request):
    api_authorized(request)
    result=api_batch_summary(batch_id)
    if not result: raise HTTPException(404,'Batch not found')
    return result

@app.post('/api/v1/process/{batch_id}')
async def api_process(batch_id: str, request: Request):
    api_authorized(request)
    c=db(); rows=c.execute("SELECT id,url FROM api_urls WHERE batch_id=? AND status='queued' ORDER BY id LIMIT 20",(batch_id,)).fetchall()
    exists=c.execute('SELECT 1 FROM api_batches WHERE batch_id=?',(batch_id,)).fetchone(); c.close()
    if not exists: raise HTTPException(404,'Batch not found')
    if not rows: return {'ok':True,'message':'No queued URLs','batch':api_batch_summary(batch_id)}
    for row_id,url in rows:
        result=await inspect(url)
        c=db(); c.execute('UPDATE api_urls SET status=?,http_code=?,checked_at=?,robots=?,noindex=?,canonical=?,title=?,error=? WHERE id=?',
            ('checked' if result['code'] is not None else 'error',result['code'],now(),result['robots'],result['noindex'],result['canonical'],result['title'],result['error'],row_id)); c.commit(); c.close()
    summary=api_batch_summary(batch_id)
    if summary and summary['queued']==0:
        c=db(); c.execute("UPDATE api_batches SET status='completed' WHERE batch_id=?",(batch_id,)); c.commit(); c.close()
        summary=api_batch_summary(batch_id)
    return {'ok':True,'processed':len(rows),'batch':summary,'note':'These are crawl-readiness checks, not confirmation of Google indexing.'}

@app.get('/api/v1/results/{batch_id}')
async def api_results(batch_id: str, request: Request):
    api_authorized(request)
    c=db(); exists=c.execute('SELECT 1 FROM api_batches WHERE batch_id=?',(batch_id,)).fetchone()
    if not exists: c.close(); raise HTTPException(404,'Batch not found')
    rows=c.execute('SELECT url,status,http_code,checked_at,robots,noindex,canonical,title,error FROM api_urls WHERE batch_id=? ORDER BY id',(batch_id,)).fetchall(); c.close()
    fields=['url','status','http_code','checked_at','robots','noindex','canonical','title','error']
    return {'batch_id':batch_id,'results':[dict(zip(fields,row)) for row in rows]}

# ---------- Telegram ----------
async def tg(method,payload=None,files=None):
    if not BOT_TOKEN: return None
    async with httpx.AsyncClient(timeout=35) as cl:
        if files: return await cl.post(f'https://api.telegram.org/bot{BOT_TOKEN}/{method}',data=payload or {},files=files)
        return await cl.post(f'https://api.telegram.org/bot{BOT_TOKEN}/{method}',json=payload or {})
async def send(chat,text): await tg('sendMessage',{'chat_id':chat,'text':str(text)[:4000],'disable_web_page_preview':True})
async def send_csv(chat,content):
    await tg('sendDocument',{'chat_id':chat},{'document':('sweet_bulk_index_report.csv',content.encode('utf-8-sig'),'text/csv')})

def google_search_url(url): return 'https://www.google.com/search?q='+quote('site:'+url)

async def process_queue(chat,limit=20,googlebot=False):
    c=db(); rows=c.execute("SELECT url FROM urls WHERE chat_id=? AND status='queued' ORDER BY id LIMIT ?",(chat,limit)).fetchall(); c.close()
    if not rows: return 'Queue-তে নতুন URL নেই। /bulk, /sitemap বা /rss দিয়ে URL যোগ করুন।'
    done=0; errors=0
    for (url,) in rows:
        r=await inspect(url,GOOGLEBOT_UA if googlebot else NORMAL_UA); save_result(chat,url,r)
        done+=1 if r['code'] is not None else 0; errors+=1 if r['code'] is None else 0
    return f"পরীক্ষা শেষ।\nমোট: {len(rows)}\nHTTP response পাওয়া গেছে: {done}\nত্রুটি: {errors}\nবাকি Queue দেখতে /queue লিখুন।\n\nনোট: Googlebot User-Agent পরীক্ষা প্রকৃত Googlebot crawl নয়।"

async def handle(msg):
    chat=msg.get('chat',{}).get('id'); text=(msg.get('text') or '').strip()
    if not chat or not text: return
    first,_,rest=text.partition('\n'); bits=first.split(maxsplit=1); cmd=bits[0].split('@')[0].lower(); arg=(bits[1] if len(bits)>1 else '')
    if rest.strip(): arg=(arg+'\n'+rest.strip()).strip()
    if cmd in ('/start','/help'):
        help_text = """Sweet Bulk Index Bot 5.2

REST API: POST /api/v1/submit; POST /api/v1/boost; GET /api/v1/status/{batch_id}; POST /api/v1/process/{batch_id}; GET /api/v1/results/{batch_id}
/add বা /bulk - সর্বোচ্চ ৫০০ URL যোগ
/sitemap URL - Sitemap থেকে URL আবিষ্কার
/rss URL - RSS/Atom feed থেকে URL আবিষ্কার
/boost URL - পেজ থেকে একই সাইটের লিংক আবিষ্কার
/sources - সংরক্ষিত Discovery Sources
/process - Queue থেকে ২০টি URL পরীক্ষা
/crawl - সাধারণ crawler check
/googlebot - Googlebot UA compatibility test
/check URL - একটি URL পরীক্ষা
/discover - Google site: search links
/queue বা /status - Queue summary
/recheck - সব URL পুনরায় Queue
/monitor on|off - প্রতি ৬ ঘণ্টায় সর্বোচ্চ ৭ দিন Automatic Recheck
/mark indexed|not_indexed|unknown URL - ম্যানুয়াল স্ট্যাটাস
/report - CSV রিপোর্ট

সীমাবদ্ধতা: এই বট Google-কে crawl/index করতে বাধ্য করতে পারে না। site: সার্চ আনুমানিক; প্রকৃত অবস্থা জানতে মালিকানাধীন Search Console property দরকার।"""
        await send(chat,help_text)
    elif cmd in ('/add','/bulk'):
        if not arg: await send(chat,'ব্যবহার:\n/bulk\nhttps://example.com/page1\nhttps://example.com/page2'); return
        a,s=add_urls(chat,arg.splitlines()); await send(chat,f'যোগ হয়েছে: {a}\nবাদ/আগে ছিল/নিরাপদ নয়: {s}\nসর্বোচ্চ ৫০০ URL একবারে।')
    elif cmd in ('/sitemap','/rss'):
        u=arg.strip()
        if not u: await send(chat,f'ব্যবহার: {cmd} https://example.com/\nSitemap বা RSS/Atom feed-এর সরাসরি URL দিন।'); return
        try:
            n,a,s,note=await register_source(chat,u,'sitemap' if cmd=='/sitemap' else 'rss'); await send(chat,f'Discovery সম্পন্ন।\nপাওয়া URL: {n}\nনতুন Queue-তে যোগ: {a}\nবাদ/আগে ছিল: {s}\n{note}\nএখন /process লিখুন।')
        except Exception as e: await send(chat,f'Discovery ব্যর্থ: {type(e).__name__}: {str(e)[:220]}')
    elif cmd=='/boost':
        u=arg.strip()
        if not safe_public_url(u): await send(chat,'ব্যবহার: /boost https://example.com/article'); return
        try:
            links,note=await discover_page_links(u,100)
            added,skipped=add_urls(chat,links,'page_link_discovery')
            await send(chat,f'Link Discovery সম্পন্ন।\nপাওয়া একই-সাইটের লিংক: {len(links)}\nনতুন Queue-তে যোগ: {added}\nবাদ/আগে ছিল: {skipped}\n{note}\nএখন /process লিখে readiness পরীক্ষা করুন।')
        except Exception as e: await send(chat,f'Discovery ব্যর্থ: {type(e).__name__}: {str(e)[:180]}')
    elif cmd=='/sources':
        c=db(); rows=c.execute('SELECT source_type,source_url,last_run,last_result FROM sources WHERE chat_id=? ORDER BY id DESC LIMIT 30',(chat,)).fetchall(); c.close()
        await send(chat,'সংরক্ষিত Source:\n'+'\n'.join(f'{x[0].upper()}: {x[1]}\nশেষ পরীক্ষা: {x[2] or "এখনো নয়"} | {x[3] or ""}' for x in rows) if rows else 'কোনো source নেই। /sitemap বা /rss দিয়ে যোগ করুন.')
    elif cmd in ('/process','/crawl','/googlebot'):
        await send(chat,await process_queue(chat,20,cmd=='/googlebot'))
    elif cmd=='/check':
        u=arg.strip()
        if not safe_public_url(u): await send(chat,'ব্যবহার: /check https://example.com/'); return
        r=await inspect(u); await send(chat,f"URL: {u}\nHTTP: {r['code'] or r['error']}\nRobots permission: {r['robots']}\nNoindex: {r['noindex']}\nCanonical: {r['canonical']}\nTitle: {r['title'] or 'not found'}")
    elif cmd in ('/discover','/indexstatus'):
        c=db(); rows=c.execute('SELECT url FROM urls WHERE chat_id=? ORDER BY id DESC LIMIT 20',(chat,)).fetchall(); c.close()
        if not rows: await send(chat,'আগে URL যোগ করুন।'); return
        await send(chat,'Google Search-এ ম্যানুয়ালি যাচাইয়ের লিংক:\n\n'+'\n\n'.join(u+'\n'+google_search_url(u) for (u,) in rows)+'\n\nsite: ফল না পাওয়া মানেই নিশ্চিত Not Indexed নয়।')
    elif cmd=='/monitor':
        mode=arg.strip().lower()
        c=db()
        if mode=='on':
            due=now(); c.execute("UPDATE urls SET auto_monitor=1,monitor_attempts=0,next_check_at=? WHERE chat_id=?",(due,chat)); c.commit(); n=c.execute('SELECT COUNT(*) FROM urls WHERE chat_id=? AND auto_monitor=1',(chat,)).fetchone()[0]; c.close(); await send(chat,f'{n}টি URL-এর Automatic Monitoring চালু হয়েছে। প্রতি ৬ ঘণ্টায় পরীক্ষা হবে, সর্বোচ্চ ৭ দিন। Google-এ ইনডেক্স নিশ্চিত হওয়ার প্রমাণ এটি নয়।')
        elif mode=='off':
            cur=c.execute('UPDATE urls SET auto_monitor=0,next_check_at=NULL WHERE chat_id=?',(chat,)); c.commit(); n=cur.rowcount; c.close(); await send(chat,f'Automatic Monitoring বন্ধ হয়েছে। আপডেট: {n}টি URL।')
        else:
            c.close(); await send(chat,'ব্যবহার: /monitor on অথবা /monitor off')
    elif cmd in ('/queue','/status'):
        c=db(); rows=c.execute("SELECT status,COUNT(*) FROM urls WHERE chat_id=? GROUP BY status",(chat,)).fetchall(); total=c.execute('SELECT COUNT(*) FROM urls WHERE chat_id=?',(chat,)).fetchone()[0]; c.close(); d=dict(rows)
        await send(chat,f"মোট URL: {total}\nQueue: {d.get('queued',0)}\nপরীক্ষিত: {d.get('checked',0)}\nত্রুটি: {d.get('error',0)}")
    elif cmd=='/recheck':
        c=db(); cur=c.execute("UPDATE urls SET status='queued' WHERE chat_id=?",(chat,)); c.commit(); n=cur.rowcount; c.close(); await send(chat,f'{n}টি URL আবার Queue-তে দেওয়া হয়েছে। /process লিখুন।')
    elif cmd=='/mark':
        p=arg.split(maxsplit=1)
        if len(p)!=2 or p[0] not in ('indexed','not_indexed','unknown'): await send(chat,'ব্যবহার: /mark indexed https://example.com/page'); return
        c=db(); cur=c.execute('UPDATE urls SET google_status=? WHERE chat_id=? AND url=?',(p[0],chat,p[1].strip())); c.commit(); n=cur.rowcount; c.close(); await send(chat,'Status আপডেট হয়েছে।' if n else 'URL পাওয়া যায়নি। আগে /add করুন।')
    elif cmd=='/report':
        c=db(); rows=c.execute('SELECT url,source,status,http_code,checked_at,robots,noindex,canonical,google_status,title,last_error FROM urls WHERE chat_id=? ORDER BY id',(chat,)).fetchall(); c.close()
        if not rows: await send(chat,'রিপোর্ট করার মতো URL নেই।'); return
        out=io.StringIO(); w=csv.writer(out); w.writerow(['URL','Source','Check Status','HTTP','Checked At','Robots','Noindex','Canonical','Manual Google Status','Title','Error']); w.writerows(rows); await send_csv(chat,out.getvalue()); await send(chat,f'CSV রিপোর্ট তৈরি হয়েছে। মোট URL: {len(rows)}')
    else: await send(chat,'কমান্ড বুঝতে পারিনি। /help লিখুন।')

# ---------- automatic monitoring scheduler ----------
async def monitoring_loop():
    # Rechecks URL availability/readiness only. It does not query Google's private index or force indexing.
    while True:
        try:
            c=db()
            due=now()
            rows=c.execute("SELECT id,chat_id,url,monitor_attempts FROM urls WHERE auto_monitor=1 AND next_check_at IS NOT NULL AND next_check_at<=? ORDER BY next_check_at LIMIT 10",(due,)).fetchall()
            api_rows=c.execute("SELECT id,batch_id,url,monitor_attempts FROM api_urls WHERE auto_monitor=1 AND next_check_at IS NOT NULL AND next_check_at<=? ORDER BY next_check_at LIMIT ?",(due,max(0,10-len(rows)))).fetchall()
            c.close()
            for row_id,chat,url,attempts in rows:
                result=await inspect(url)
                attempts+=1
                active=attempts<28
                next_at=(datetime.now(timezone.utc)+timedelta(hours=6)).isoformat(timespec='seconds') if active else None
                c=db(); c.execute("UPDATE urls SET status=?,http_code=?,checked_at=?,robots=?,noindex=?,canonical=?,title=?,last_error=?,monitor_attempts=?,auto_monitor=?,next_check_at=? WHERE id=?",('checked' if result['code'] is not None else 'error',result['code'],now(),result['robots'],result['noindex'],result['canonical'],result['title'],result['error'],attempts,1 if active else 0,next_at,row_id)); c.commit(); c.close()
                if not active: await send(chat,f'Automatic Monitoring শেষ: {url} । ৭ দিনের নির্ধারিত পরীক্ষা সম্পন্ন হয়েছে। Google indexing নিশ্চিত নয়।')
            for row_id,batch_id,url,attempts in api_rows:
                result=await inspect(url); attempts+=1; active=attempts<28
                next_at=(datetime.now(timezone.utc)+timedelta(hours=6)).isoformat(timespec='seconds') if active else None
                c=db(); c.execute("UPDATE api_urls SET status=?,http_code=?,checked_at=?,robots=?,noindex=?,canonical=?,title=?,error=?,monitor_attempts=?,auto_monitor=?,next_check_at=? WHERE id=?",('checked' if result['code'] is not None else 'error',result['code'],now(),result['robots'],result['noindex'],result['canonical'],result['title'],result['error'],attempts,1 if active else 0,next_at,row_id)); c.commit(); c.close()
        except Exception:
            pass
        await asyncio.sleep(60)

_monitor_task=None
@app.on_event('startup')
async def start_monitoring():
    global _monitor_task
    _monitor_task=asyncio.create_task(monitoring_loop())

@app.on_event('shutdown')
async def stop_monitoring():
    global _monitor_task
    if _monitor_task:
        _monitor_task.cancel()
        try: await _monitor_task
        except asyncio.CancelledError: pass

@app.get('/',response_class=PlainTextResponse)
async def home(): return 'Sweet Bulk Index Bot 5.2 API and Telegram Bot are running.'
@app.get('/health',response_class=PlainTextResponse)
async def health(): return 'OK'
@app.get('/setup-webhook/{key}')
async def setup_webhook(key:str,request:Request):
    if not SETUP_KEY or key!=SETUP_KEY: raise HTTPException(403,'Forbidden')
    if not BOT_TOKEN or not WEBHOOK_SECRET: raise HTTPException(500,'Missing environment variables')
    url=str(request.base_url).rstrip('/')+'/telegram/webhook'
    async with httpx.AsyncClient(timeout=20) as cl:
        r=await cl.post(f'https://api.telegram.org/bot{BOT_TOKEN}/setWebhook',json={'url':url,'secret_token':WEBHOOK_SECRET,'allowed_updates':['message']})
    return r.json()
@app.post('/telegram/webhook')
async def webhook(request:Request):
    if WEBHOOK_SECRET and request.headers.get('X-Telegram-Bot-Api-Secret-Token','')!=WEBHOOK_SECRET: raise HTTPException(403,'Forbidden')
    data=await request.json(); msg=data.get('message')
    if msg:
        try: await handle(msg)
        except Exception as e:
            if msg.get('chat',{}).get('id'): await send(msg['chat']['id'],f'কাজটি সম্পন্ন হয়নি: {type(e).__name__}: {str(e)[:180]}')
    return {'ok':True}
