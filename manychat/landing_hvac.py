"""
Landing de HVAC (hvacexpress.online) — 2026-12-15.

Una sola página para anuncios de Meta: todo empuja a LLAMAR al número de Lead Smart (oferta HVAC).
Se sirve desde este mismo servicio de Railway:
  · en el dominio propio (LANDING_HVAC_HOSTS, por defecto hvacexpress.online y www.) → "/", "/privacy", "/terms"
  · vista previa en cualquier dominio → "/lp/hvac", "/lp/hvac/privacy", "/lp/hvac/terms"

Variables (Railway):
  LANDING_HVAC_PHONE   +1XXXXXXXXXX  (si falta se usa MESSENGER_HVAC_PHONES de Emma Taylor; sin número la página
                       muestra "número pendiente" y no tiene botón)
  LANDING_HVAC_PIXEL   id del píxel de Meta (opcional) — manda PageView y Contact al tocar "Call"
"""
import html
import json
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

router = APIRouter()

MARCA = "HVAC Express"
DOMINIO = "hvacexpress.online"
EMAIL = f"support@{DOMINIO}"
HORARIO = "Mon–Fri 7AM–7PM · Sat 10AM–4PM · Sun 10AM–2PM (Central Time)"


def _hosts() -> set[str]:
    v = os.environ.get("LANDING_HVAC_HOSTS") or f"{DOMINIO},www.{DOMINIO}"
    return {h.strip().lower() for h in v.split(",") if h.strip()}


def _telefono() -> str:
    tel = (os.environ.get("LANDING_HVAC_PHONE") or "").strip()
    if not tel:
        try:
            tel = str(next(iter(json.loads(os.environ.get("MESSENGER_HVAC_PHONES") or "{}").values()), ""))
        except Exception:
            tel = ""
    digitos = "".join(ch for ch in tel if ch.isdigit())
    if len(digitos) == 10:
        digitos = "1" + digitos
    return "+" + digitos if len(digitos) == 11 else ""


def _visible(tel: str) -> str:
    return f"({tel[2:5]}) {tel[5:8]}-{tel[8:]}" if tel else ""


def _pixel() -> str:
    pid = "".join(ch for ch in os.environ.get("LANDING_HVAC_PIXEL", "") if ch.isdigit())
    if not pid:
        return ""
    return f"""<script>
!function(f,b,e,v,n,t,s){{if(f.fbq)return;n=f.fbq=function(){{n.callMethod?n.callMethod.apply(n,arguments):n.queue.push(arguments)}};
if(!f._fbq)f._fbq=n;n.push=n;n.loaded=!0;n.version='2.0';n.queue=[];t=b.createElement(e);t.async=!0;
t.src=v;s=b.getElementsByTagName(e)[0];s.parentNode.insertBefore(t,s)}}(window,document,'script',
'https://connect.facebook.net/en_US/fbevents.js');fbq('init','{pid}');fbq('track','PageView');
</script>"""


CSS = """
:root{--ink:#0f1b2d;--mute:#5b6b80;--line:#e3e8ef;--bg:#f6f8fb;--fire:#ff5a1f;--fire2:#e8430a;--ice:#1f7aff;
--ok:#14a05a;--r:16px}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:var(--ink);
background:#fff;line-height:1.5;-webkit-font-smoothing:antialiased;padding-bottom:84px}
a{color:inherit}
.wrap{max-width:1040px;margin:0 auto;padding:0 20px}
header{border-bottom:1px solid var(--line);background:#fff;position:sticky;top:0;z-index:5}
header .wrap{display:flex;align-items:center;justify-content:space-between;height:60px}
@media(max-width:759px){header .status span:last-child{font-size:12px}.logo{font-size:17px}header .wrap{gap:10px}}
.logo{display:flex;align-items:center;gap:8px;font-weight:800;font-size:19px;letter-spacing:-.3px;text-decoration:none}
.logo svg{width:28px;height:28px}
.logo b{color:var(--fire)}
.hcall{display:none;align-items:center;gap:8px;font-weight:700;text-decoration:none;color:var(--fire2)}
.status{display:inline-flex;align-items:center;gap:7px;font-size:13px;font-weight:600;color:var(--mute)}
.dot{width:9px;height:9px;border-radius:50%;background:#aab4c2}
.status.open .dot{background:var(--ok);box-shadow:0 0 0 4px rgba(20,160,90,.15)}
.status.open{color:var(--ok)}
.hero{background:linear-gradient(160deg,#fff7f2 0%,#fff 45%,#f1f6ff 100%);padding:38px 0 34px}
.kicker{display:inline-block;background:#ffe9df;color:var(--fire2);font-weight:700;font-size:13px;padding:6px 12px;
border-radius:999px;margin-bottom:14px}
h1{font-size:34px;line-height:1.12;letter-spacing:-.8px;font-weight:850;max-width:640px}
h1 em{font-style:normal;color:var(--fire)}
.sub{font-size:18px;color:var(--mute);margin:14px 0 22px;max-width:560px}
.btn{display:flex;align-items:center;justify-content:center;gap:10px;background:var(--fire);color:#fff;
text-decoration:none;font-weight:800;font-size:20px;padding:18px 22px;border-radius:var(--r);
box-shadow:0 10px 24px rgba(255,90,31,.35);transition:transform .15s,background .15s;max-width:460px}
.btn:hover{background:var(--fire2);transform:translateY(-1px)}
.btn svg{width:24px;height:24px;flex:none}
.btn small{display:block;font-size:13px;font-weight:600;opacity:.9}
.btn.off{background:#c3ccd8;box-shadow:none;pointer-events:none}
.note{font-size:13px;color:var(--mute);margin-top:10px}
.checks{display:flex;flex-wrap:wrap;gap:8px 18px;margin-top:20px;font-weight:600;font-size:15px}
.checks span{display:flex;align-items:center;gap:6px}
.checks svg{width:18px;height:18px;color:var(--ok)}
section{padding:40px 0}
h2{font-size:26px;letter-spacing:-.5px;margin-bottom:6px}
.lead{color:var(--mute);margin-bottom:22px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
.card{border:1px solid var(--line);border-radius:var(--r);padding:16px;background:#fff}
.card h3{font-size:16px;margin:8px 0 2px}
.card p{font-size:14px;color:var(--mute)}
.ico{width:40px;height:40px;border-radius:12px;display:grid;place-items:center;font-size:21px}
.hot{background:#fff0e8}.cold{background:#eaf2ff}.gray{background:#f0f3f7}
.alt{background:var(--bg)}
.steps{display:grid;gap:12px}
.step{display:flex;gap:14px;align-items:flex-start;background:#fff;border:1px solid var(--line);border-radius:var(--r);
padding:16px}
.num{flex:none;width:34px;height:34px;border-radius:50%;background:var(--ink);color:#fff;display:grid;
place-items:center;font-weight:800}
.step h3{font-size:16px}.step p{font-size:14px;color:var(--mute)}
.warn{border-left:4px solid var(--fire);background:#fff7f2;padding:14px 16px;border-radius:10px;font-size:14px;
margin-top:18px}
.cta{background:var(--ink);color:#fff;text-align:center;border-radius:22px;padding:32px 22px}
.cta h2{color:#fff}.cta p{color:#b9c4d4;margin:6px 0 20px}
.cta .btn{margin:0 auto}
footer{border-top:1px solid var(--line);padding:26px 0 30px;font-size:12.5px;color:var(--mute)}
footer p{margin-bottom:10px}
footer nav{display:flex;gap:16px;margin-bottom:12px;font-weight:600}
.bar{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid var(--line);padding:10px 14px;
z-index:9;box-shadow:0 -6px 20px rgba(15,27,45,.08)}
.bar .btn{max-width:none;font-size:18px;padding:15px}
.doc{max-width:760px;margin:0 auto;padding:34px 20px}
.doc h1{font-size:28px;margin-bottom:6px}.doc h2{font-size:18px;margin:22px 0 6px}
.doc p,.doc li{color:#33445a;font-size:15px;margin-bottom:8px}.doc ul{padding-left:20px}
@media(min-width:760px){
 body{padding-bottom:0}.bar{display:none}.hcall{display:flex}
 h1{font-size:50px}.hero{padding:64px 0 56px}.grid{grid-template-columns:repeat(4,1fr)}
 .steps{grid-template-columns:repeat(3,1fr)}.step{flex-direction:column}
}
"""

ICO_TEL = ('<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M6.6 10.8a15.1 15.1 0 0 0 6.6 '
           '6.6l2.2-2.2a1 1 0 0 1 1-.25 11.4 11.4 0 0 0 3.6.57 1 1 0 0 1 1 1V20a1 1 0 0 1-1 1A17 17 0 0 1 3 4a1 1 0 '
           '0 1 1-1h3.5a1 1 0 0 1 1 1c0 1.25.2 2.45.57 3.57a1 1 0 0 1-.25 1z"/></svg>')
ICO_OK = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" '
          'stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>')
LOGO = ('<svg viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="9" fill="#0f1b2d"/>'
        '<path d="M16 6c3 4 6 6.5 6 11a6 6 0 0 1-12 0c0-2.6 1.3-4.4 3-6 .2 2 1 3.2 2.5 3.6C15 11.5 15.3 8.7 16 6z" '
        'fill="#ff5a1f"/></svg>')


def _boton(tel: str, texto: str, sub: str = "") -> str:
    if not tel:
        return f'<span class="btn off">{ICO_TEL}<span>Phone number coming soon</span></span>'
    sub = f"<small>{sub}</small>" if sub else ""
    return (f'<a class="btn" href="tel:{tel}" data-call>{ICO_TEL}<span>{texto}{sub}</span></a>')


def _pie(pref: str = "") -> str:
    return f"""<footer><div class="wrap">
<nav><a href="{pref}/privacy">Privacy Policy</a><a href="{pref}/terms">Terms of Use</a></nav>
<p>{MARCA} is a free referral service. Calls are answered by or connected to independent, third-party heating and
cooling service providers in your area. {MARCA} does not perform any HVAC work and does not employ the technicians.
Not all providers are available in every area. Pricing, availability, licensing and service details are set by the
provider; confirm them directly before any work starts.</p>
<p>Calls may be recorded for quality purposes. Phone lines are open {HORARIO}. In case of a gas smell or a carbon
monoxide alarm, leave your home and call 911 or your gas utility first.</p>
<p>© {MARCA} · {DOMINIO}</p></div></footer>"""


def _pagina(pref: str = "") -> str:
    base = pref or "/"
    tel = _telefono()
    vis = _visible(tel)
    sub_btn = vis if vis else ""
    status_js = """<script>
(function(){try{
var d=new Date(new Date().toLocaleString('en-US',{timeZone:'America/Chicago'})),w=d.getDay(),h=d.getHours()+d.getMinutes()/60;
var o={0:[10,14],1:[7,19],2:[7,19],3:[7,19],4:[7,19],5:[7,19],6:[10,16]}[w];
var open=h>=o[0]&&h<o[1];document.querySelectorAll('.status').forEach(function(e){
e.classList.toggle('open',open);e.querySelector('span:last-child').textContent=open?'Technicians available now':'Lines closed · call during business hours';});
}catch(e){}
document.querySelectorAll('[data-call]').forEach(function(a){a.addEventListener('click',function(){
try{window.fbq&&fbq('track','Contact');}catch(e){}});});})();
</script>"""
    hcall = f'<a class="hcall" href="tel:{tel}" data-call>{ICO_TEL.replace("<svg", "<svg width=18 height=18")}{vis}</a>' \
        if tel else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{MARCA} — No Heat? Talk to a Local HVAC Technician Today</title>
<meta name="description" content="Furnace not working? Heater blowing cold air? Call now and get connected with a licensed local heating & cooling technician.">
<meta name="robots" content="noindex">
<link rel="icon" href="data:image/svg+xml,{html.escape(LOGO.replace('aria-hidden="true"', 'xmlns="http://www.w3.org/2000/svg"'))}">
<style>{CSS}</style>{_pixel()}</head><body>
<header><div class="wrap"><a class="logo" href="{base}">{LOGO}<span>HVAC <b>Express</b></span></a>
<span class="status"><span class="dot"></span><span>{HORARIO.split(' (')[0]}</span></span>{hcall}</div></header>

<div class="hero"><div class="wrap">
<span class="kicker">🔥 Heating repair · Help today</span>
<h1>No heat? Talk to a <em>local HVAC technician</em> today.</h1>
<p class="sub">Furnace shutting off, blowing cold air or making strange noises? One quick call connects you with a
licensed heating &amp; cooling pro near you.</p>
{_boton(tel, "Call Now — Free Call", sub_btn)}
<p class="note">Free to call · No obligation · Licensed local technicians</p>
<div class="checks"><span>{ICO_OK}Fast response</span><span>{ICO_OK}Licensed &amp; insured pros</span>
<span>{ICO_OK}Repairs &amp; replacements</span></div>
</div></div>

<section><div class="wrap">
<h2>We can help with</h2><p class="lead">Heating and cooling problems of any size, in homes and rentals.</p>
<div class="grid">
<div class="card"><div class="ico hot">🔥</div><h3>No heat</h3><p>Furnace won't turn on or keeps shutting off.</p></div>
<div class="card"><div class="ico cold">🌬️</div><h3>Cold air</h3><p>Heater running but blowing cold air.</p></div>
<div class="card"><div class="ico gray">🔊</div><h3>Strange noises</h3><p>Banging, rattling or squealing blower.</p></div>
<div class="card"><div class="ico hot">🌡️</div><h3>Thermostat</h3><p>Not responding or wrong temperature.</p></div>
<div class="card"><div class="ico gray">♨️</div><h3>Heat pumps &amp; boilers</h3><p>Repairs, tune-ups and service.</p></div>
<div class="card"><div class="ico cold">❄️</div><h3>AC repair</h3><p>Not cooling, leaking or not turning on.</p></div>
<div class="card"><div class="ico gray">🧰</div><h3>Tune-ups</h3><p>Seasonal cleaning and safety checks.</p></div>
<div class="card"><div class="ico hot">🏠</div><h3>New systems</h3><p>Furnace, AC and heat pump replacement.</p></div>
</div></div></section>

<section class="alt"><div class="wrap">
<h2>How it works</h2><p class="lead">Getting help takes less than a minute.</p>
<div class="steps">
<div class="step"><span class="num">1</span><div><h3>Tap "Call Now"</h3><p>Your call is free and there's no obligation.</p></div></div>
<div class="step"><span class="num">2</span><div><h3>Tell us your problem</h3><p>Answer a quick question so we can find a pro in your area.</p></div></div>
<div class="step"><span class="num">3</span><div><h3>Talk to a technician</h3><p>Get your heat back with a licensed local pro.</p></div></div>
</div>
<div class="warn"><b>Don't wait for a cold night.</b> A furnace that keeps shutting off or making noise usually gets
worse. Smell gas or hear a CO alarm? Leave the house and call 911 first.</div>
</div></section>

<section><div class="wrap"><div class="cta">
<h2>Get your heat back today</h2><p>Licensed local technicians are ready to help.</p>
{_boton(tel, "Call Now", sub_btn)}
</div></div></section>
{_pie(pref)}
<div class="bar">{_boton(tel, "Call a Technician Now", sub_btn)}</div>
{status_js}</body></html>"""


def _doc(titulo: str, cuerpo: str, pref: str = "") -> str:
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{titulo} — {MARCA}</title><style>{CSS}</style></head><body style="padding-bottom:0">
<header><div class="wrap"><a class="logo" href="{pref or '/'}">{LOGO}<span>HVAC <b>Express</b></span></a></div></header>
<div class="doc"><h1>{titulo}</h1><p>Last updated: December 15, 2026</p>{cuerpo}</div>{_pie(pref)}</body></html>"""


PRIVACY = f"""
<p>This policy explains what information {MARCA} ("we") collects through {DOMINIO} and how it is used.</p>
<h2>Information we collect</h2><ul>
<li>When you call the number on this site, the call is handled by a call-tracking provider and connected to an
independent service provider. Your phone number, the area you call from, the ZIP code you enter and the call itself may
be recorded and stored for quality, routing and billing purposes.</li>
<li>Basic technical data from your visit (browser, device, pages viewed), including through advertising tools such as
the Meta Pixel, to measure our ads.</li></ul>
<h2>How we use it</h2><ul><li>To connect you with a local heating and cooling provider.</li>
<li>To measure and improve our advertising and service quality.</li></ul>
<h2>Sharing</h2><p>We share call information with the service providers and call-routing partners needed to handle your
request. We do not sell your personal information for money.</p>
<h2>Your choices</h2><p>You can block cookies in your browser and opt out of personalized ads in your Meta ad
settings. To ask about or delete your information, write to {EMAIL}.</p>
<h2>Children</h2><p>This site is not directed at children under 13.</p>"""

TERMS = f"""
<p>By using {DOMINIO} you agree to these terms.</p>
<h2>Referral service</h2><p>{MARCA} is a free referral service that connects callers with independent, third-party
heating and cooling service providers. We do not perform any HVAC work, do not employ the technicians and are not
responsible for their work, prices, licensing or availability. Any agreement for service is between you and the
provider.</p>
<h2>No guarantee of availability</h2><p>Providers may not be available in every area or at every time. Phone lines
are open {HORARIO}.</p>
<h2>Emergencies</h2><p>If you smell gas or a carbon monoxide alarm goes off, leave your home and call 911 or your gas
utility before anything else.</p>
<h2>Contact</h2><p>{EMAIL}</p>"""


def _es_landing(request: Request) -> bool:
    return (request.headers.get("host") or "").split(":")[0].lower() in _hosts()


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def raiz(request: Request):
    if not _es_landing(request):
        raise HTTPException(status_code=404)
    return HTMLResponse(_pagina(""), headers={"Cache-Control": "public, max-age=300"})


@router.get("/privacy", response_class=HTMLResponse, include_in_schema=False)
async def privacidad(request: Request):
    if not _es_landing(request):
        raise HTTPException(status_code=404)
    return HTMLResponse(_doc("Privacy Policy", PRIVACY))


@router.get("/terms", response_class=HTMLResponse, include_in_schema=False)
async def terminos(request: Request):
    if not _es_landing(request):
        raise HTTPException(status_code=404)
    return HTMLResponse(_doc("Terms of Use", TERMS))


@router.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots(request: Request):
    if not _es_landing(request):
        raise HTTPException(status_code=404)
    return PlainTextResponse("User-agent: *\nDisallow:\n")


# Vista previa en el dominio de Railway (mismo contenido).
@router.get("/lp/hvac", response_class=HTMLResponse, include_in_schema=False)
async def vista_previa():
    return HTMLResponse(_pagina("/lp/hvac"))


@router.get("/lp/hvac/{doc}", response_class=HTMLResponse, include_in_schema=False)
async def vista_previa_doc(doc: str):
    if doc == "privacy":
        return HTMLResponse(_doc("Privacy Policy", PRIVACY, "/lp/hvac"))
    if doc == "terms":
        return HTMLResponse(_doc("Terms of Use", TERMS, "/lp/hvac"))
    raise HTTPException(status_code=404)
