"""Shared, offline visual system for Gateway. All message markup is escaped."""
import html,re,hashlib,base64
E=lambda x:html.escape(str(x),quote=True)
from datetime import datetime,timezone
def local_time(value,tz=None):
    """Display an aware instant in the device timezone; never change stored UTC."""
    try:
        if isinstance(value,str):
            d=datetime.fromisoformat(value.replace("Z","+00:00"))
        elif isinstance(value,datetime):d=value
        else:return "Unknown time"
        if d.tzinfo is None or d.utcoffset() is None:return "Unknown time"
        local=d.astimezone(tz)
        offset=local.strftime("%z")
        if len(offset)!=5:return "Unknown time"
        return local.strftime("%Y-%m-%d %H:%M")+" UTC"+offset[:3]+":"+offset[3:]
    except (ValueError,TypeError,OverflowError,OSError):return "Unknown time"
FONT='"Segoe UI Variable Text","Segoe UI",Tahoma,Arial,sans-serif'
BASE="""
:root{color-scheme:dark;--bg:#1b1924;--sidebar:#211e2c;--panel:#262331;--hover:#302b3d;--line:#383443;--fg:#ebe8f2;--muted:#aaa5b8;--dim:#888297;--accent:#b4a3ed;--green:#62c5a5}
*{box-sizing:border-box}html,body{margin:0;min-height:100%;background:var(--bg);color:var(--fg);font-family:FONT_TOKEN;font-size:14px;line-height:1.55}a{color:var(--accent);text-decoration:none}a:hover{color:#d7cafa}button,input,textarea,select{font:inherit;color:inherit}button,a,input,textarea,select{outline-offset:3px}a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--accent)}::selection{background:#574874;color:white}::-webkit-scrollbar{width:8px;height:8px}::-webkit-scrollbar-thumb{background:#4c4759;border-radius:8px;border:2px solid var(--bg)}::-webkit-scrollbar-track{background:transparent}h1,h2,h3,p{margin:0}h1{font-size:24px;line-height:1.25;letter-spacing:-.45px;font-weight:650}h2{font-size:16px;line-height:1.4;font-weight:650}h3{font-size:14px;font-weight:650}small,.muted,.meta{color:var(--muted);font-size:12px}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;font-size:13px}th{font-weight:500;color:var(--muted);font-size:12px}tr:last-child td,tr:last-child th{border-bottom:0}strong{font-weight:650}.scroll{overflow:auto}.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:18px}.eyebrow{font-size:11px;font-weight:650;letter-spacing:1.1px;text-transform:uppercase;color:var(--muted)}.pill{display:inline-flex;align-items:center;gap:6px;color:var(--muted);padding:4px 9px;border:1px solid var(--line);border-radius:6px;font-size:12px}.dot{width:7px;height:7px;border-radius:50%;display:inline-block;background:var(--green)}.action{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:8px 12px;border:1px solid var(--line);background:var(--hover);border-radius:7px;font-size:12px;font-weight:600}.action:hover{background:#453b59}.primary{background:#7c6aab;border-color:#9d8cc7;color:#fff}.section-heading{display:flex;align-items:center;justify-content:space-between;gap:14px;margin:18px 0 8px}.page{max-width:1160px;padding:20px 24px 26px;margin:0 auto}.page-head{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;margin-bottom:16px}.page-head p{margin-top:8px}.metric-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px}.metric{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}.metric b{display:block;font-size:23px;font-weight:650;letter-spacing:-.8px;margin-top:9px;font-variant-numeric:tabular-nums}.metric small{display:block;margin-top:3px}.table-panel{border:1px solid var(--line);border-radius:9px;overflow:hidden;background:var(--panel)}footer{font-size:12px;color:var(--dim);padding:22px 0}.metric progress{width:100%;height:8px;accent-color:var(--accent);margin:14px 0 5px}.note{padding:12px 15px;border:1px solid var(--line);border-radius:8px;color:var(--muted);font-size:13px;margin:12px 0}.code-inline{font:12px Consolas,monospace;background:#302b3b;border-radius:4px;padding:2px 5px;unicode-bidi:isolate}.rich{font-size:14px;line-height:1.8;overflow-wrap:anywhere}.rich p{margin:8px 0}.rich h2{font-size:18px;margin:14px 0 5px}.rich h3{font-size:16px;margin:17px 0 8px}.rich ul,.rich ol{margin:8px 0;padding-inline-start:24px}.rich li{margin:5px 0}.rich pre{direction:ltr;text-align:left;white-space:pre-wrap;overflow-wrap:anywhere;background:#181620;border:1px solid var(--line);border-radius:8px;padding:13px;font:12px/1.65 Consolas,monospace}.rich blockquote{border-inline-start:3px solid var(--accent);margin:10px 0;padding:5px 12px;color:var(--muted)}.rich hr{border:0;border-top:1px solid var(--line);margin:20px 0}
@media(max-width:740px){.page{padding:20px 16px}.page-head{flex-direction:column}.metric-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
""".replace("FONT_TOKEN",FONT)
THREAD="""
.layout{display:grid;grid-template-columns:218px minmax(0,1fr);height:100vh;overflow:hidden}.sidebar{background:var(--sidebar);border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0;padding:12px 8px 8px}.brand{padding:0 8px 10px;display:flex;align-items:center;gap:10px;font-weight:650;font-size:15px}.brand-mark{width:25px;height:25px;display:grid;place-items:center;background:#55466f;border-radius:6px;color:#e4d6ff;font-size:15px}.search{background:#1c1a24;border:1px solid var(--line);border-radius:7px;padding:8px 10px;width:100%;margin-bottom:8px;font-size:12px}.thread-list{flex:1;overflow:auto;min-height:0}.group{font-size:11px;color:var(--dim);font-weight:600;text-transform:uppercase;letter-spacing:.65px;margin:11px 8px 3px}.thread-link{display:block;border-radius:7px;margin:2px 0;padding:6px 8px;color:var(--fg);border:1px solid transparent}.thread-link:hover{background:var(--hover)}.thread-link.active{background:#3c3350;border-color:#514467;color:#f3edff}.thread-link .thread-title{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13px;font-weight:550}.thread-link small{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:11px;margin-top:2px}.compact-account{padding:4px 8px 8px;border-bottom:1px solid var(--line)}.compact-account .group{margin:3px 0 5px}.quota-row{display:flex;justify-content:space-between;gap:8px;font-size:11px;margin-top:5px}.quota-row b{font-variant-numeric:tabular-nums}.quota-track{height:4px;background:#383342;border-radius:4px;margin:3px 0}.quota-track i{display:block;height:4px;border-radius:4px;background:var(--accent)}.compact-account small{display:block;font-size:10px;line-height:1.4}.usage-stamp{margin-top:7px}.side-foot{border-top:1px solid var(--line);padding-top:10px;margin-top:8px}.side-foot a{display:block;padding:8px 9px;font-size:12px;color:var(--muted)}.side-foot a:hover{background:var(--hover);border-radius:7px;color:var(--fg)}.workspace{height:100vh;min-width:0;display:flex;flex-direction:column}.chat-top{height:auto;min-height:40px;border-bottom:1px solid var(--line);padding:8px 18px;display:flex;align-items:center;justify-content:space-between;gap:14px;background:var(--bg)}.chat-top .crumb{font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.chat-top b{font-size:14px;color:var(--fg);font-weight:600}.chat-body{display:grid;grid-template-columns:minmax(0,1fr) 198px;flex:1;min-height:0}.conversation{overflow:auto;min-width:0;scrollbar-gutter:stable}.reading{max-width:820px;margin:0 auto;padding:15px 22px 24px}.inspector{border-left:1px solid var(--line);padding:12px 11px;overflow:auto;background:#1e1c28}.inspector .token-card{border-bottom:1px solid var(--line);padding:8px 0}.token-card b{font-size:20px;display:block;letter-spacing:-.4px;font-variant-numeric:tabular-nums}.model-line{padding:10px 0}.model-line .row{display:flex;justify-content:space-between;gap:6px;font-size:12px}.track{height:5px;border-radius:5px;background:#34303e;margin:6px 0}.track i{height:100%;display:block;background:#ab98db;border-radius:5px}.message{margin:10px 0 15px}.message.user{max-width:87%;margin-inline-start:auto;background:#302b3b;border:1px solid #3c3648;border-radius:12px;padding:10px 13px}.message.assistant{padding:4px 2px}.message .role{font-size:12px;color:var(--muted);font-weight:650;display:flex;gap:8px;align-items:center;margin-bottom:8px}.avatar{display:inline-grid;place-items:center;width:23px;height:23px;border-radius:7px;background:#443657;color:#d5c5fa;font-size:11px}.message.user .avatar{background:#51465f}.turn{font-size:11px;color:var(--dim);display:flex;align-items:center;gap:9px;margin:22px 0 8px}.turn:after{content:'';height:1px;flex:1;background:var(--line)}.composer-wrap{border-top:1px solid var(--line);padding:7px 18px 10px;background:var(--bg)}.composer{max-width:820px;margin:auto;display:flex;align-items:center;justify-content:space-between;gap:14px;border:1px solid #494154;background:#2a2634;padding:8px 12px;border-radius:9px}.composer p{font-size:12px;color:var(--muted);margin-top:3px}.pagination{display:flex;flex-wrap:wrap;align-items:center;gap:5px;margin:2px 0 10px}.pagination a{padding:4px 8px;border:1px solid var(--line);border-radius:5px;font-size:12px;color:var(--muted)}.pagination .current{background:#473a60;color:var(--fg);border-color:#67537f}.dashboard-content{overflow:auto;padding:30px;flex:1}.dashboard-content .page{padding:0;max-width:980px}.empty{margin:35px 0;color:var(--muted)}.thread-count{font-size:12px;color:var(--muted)}[hidden]{display:none!important}
@media(max-width:1080px){.chat-body{grid-template-columns:minmax(0,1fr)}.inspector{display:none}.reading{max-width:800px}.chat-top{padding:12px 18px}}@media(max-width:680px){.layout{grid-template-columns:170px minmax(0,1fr)}.sidebar{padding:12px 6px}.reading{padding:18px 16px}.composer-wrap{padding:9px}.composer{align-items:flex-start;flex-direction:column}.chat-top .pill{display:none}.dashboard-content{padding:18px}}
"""
SCRIPT="""(()=>{const input=document.getElementById('thread-search');if(input)input.addEventListener('input',()=>{const q=input.value.toLocaleLowerCase().trim();document.querySelectorAll('.thread-link').forEach(a=>a.hidden=!!q&&!a.textContent.toLocaleLowerCase().includes(q));document.querySelectorAll('.thread-group').forEach(g=>g.hidden=!g.querySelector('.thread-link:not([hidden])'))});const last=document.querySelector('[data-latest]');if(last)requestAnimationFrame(()=>last.scrollIntoView({block:'start'}));})();"""
CSP="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-"+base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()+"'; base-uri 'none'; form-action 'none'"
def document(title,body,css="",script=False):
    return '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="'+E(CSP if script else "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")+'"><title>'+E(title)+'</title><style>'+BASE+css+'</style>'+body+('<script>'+SCRIPT+'</script>' if script else '')+'</html>'
def inline(text):
    # Parse only plain text, bold and inline code. Escaping occurs per token.
    parts=re.split(r'(`[^`\n]+`|\*\*[^*\n]+\*\*)',text)
    return ''.join('<code class="code-inline">'+E(p[1:-1])+'</code>' if p.startswith('`') and p.endswith('`') and len(p)>2 else '<strong>'+E(p[2:-2])+'</strong>' if p.startswith('**') and p.endswith('**') and len(p)>4 else E(p) for p in parts)
def rich(text):
    lines=text.splitlines();out=[];paragraph=[];lst=None;code=None
    def flush():
        if paragraph:out.append('<p dir="auto">'+ '<br>'.join(inline(x) for x in paragraph)+'</p>');paragraph.clear()
    def endlist():
        nonlocal lst
        if lst:out.append('</'+lst+'>');lst=None
    for line in lines:
        if line.lstrip().startswith('```'):
            flush();endlist()
            if code is None:code=[]
            else:out.append('<pre><code>'+E('\n'.join(code))+'</code></pre>');code=None
            continue
        if code is not None:code.append(line);continue
        if not line.strip():flush();endlist();continue
        h=re.match(r'^\s{0,3}(#{1,6})\s+(.+)$',line)
        li=re.match(r'^\s*(?:([-*+])|(\d+)\.)\s+(.+)$',line)
        if h:
            flush();endlist();tag='h2' if len(h[1])<=2 else 'h3';out.append('<'+tag+' dir="auto">'+inline(h[2])+'</'+tag+'>')
        elif li:
            flush();kind='ul' if li[1] else 'ol'
            if lst!=kind:endlist();lst=kind;out.append('<'+kind+'>')
            out.append('<li dir="auto">'+inline(li[3])+'</li>')
        elif line.strip() in ('---','***','___'):
            flush();endlist();out.append('<hr>')
        elif line.startswith('> '):
            flush();endlist();out.append('<blockquote dir="auto">'+inline(line[2:])+'</blockquote>')
        else:endlist();paragraph.append(line)
    flush();endlist()
    if code is not None:out.append('<pre><code>'+E('\n'.join(code))+'</code></pre>')
    return '<div class="rich">'+''.join(out)+'</div>'
