"""Refresh offers.json, the list the AppliCute app downloads. Standard library only.

1. Finds new computer science internships in Tunisia on the sites of SOURCES.
2. Re-reads every known offer to pick up new end dates and removals.
3. Asks Himalayas for fully remote internships abroad that accept people living in Tunisia.
4. Adds the offers of picked.json, chosen by hand from other sites.

Only pages allowed by each site's robots.txt are read, slowly. LinkedIn and
EmploiTunisie do not allow it, so they are left out. A page or a site that cannot
be read keeps its previous offers.

bundled.json lists the offers that ship inside the app.
This folder is public: keep names, CVs and personal notes out of it.
Run: python update_offers.py
"""
import datetime as dt
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'offers.json'
BUNDLED = ROOT / 'bundled.json'
PICKED = ROOT / 'picked.json'

# name -> (where offers are listed, address every offer starts with)
SOURCES = {
    'Stage.tn': ('https://stage.tn/rss', 'https://stage.tn/offres/'),
    'Tanitjobs': ('https://www.tanitjobs.com/sitemap_offres.xml', 'https://www.tanitjobs.com/job/'),
    'Hi Talents': ('https://hi-talents.com/sitemap.xml', 'https://hi-talents.com/internships/'),
    'Keejob': ('https://www.keejob.com/sitemap-jobs.xml', 'https://www.keejob.com/offres-emploi/'),
    'ITJob': ('https://itjob.tn/sitemap.xml', 'https://itjob.tn/offres-emploi/'),
}
# Public API. Its terms (himalayas.app/terms#api): keep the apply link unchanged, name Himalayas
# as the source, drop expired jobs, and show the jobs only in one's own app.
HIMALAYAS = 'https://himalayas.app/jobs/api/search'
MAX_PER_COMPANY = 4
MAX_NEW_PAGES = 120  # per site and per run, newest first; the rest waits for the next run
MAX_AGE_DAYS = 60    # listings not touched for longer are ignored
WORKERS = 5          # one per site
PAUSE = 0.3          # seconds between two requests to the same site

# Technologies that decide the match level.
SKILLS = {
    'React Native': r'react[ -]?native', 'React': r'\breact(?:\.?js)?\b(?![ -]?native)',
    'Node.js': r'\bnode(?:\.?js)?\b', 'Flutter': r'\bflutter\b', 'Angular': r'\bangular\b',
    'TypeScript': r'\btypescript\b', 'JavaScript': r'\bjavascript\b', 'Express.js': r'\bexpress(?:\.?js)\b',
    'Spring Boot': r'\bspring(?:[ -]?boot)?\b', 'MongoDB': r'\bmongo(?:db)?\b',
    'PostgreSQL': r'\bpostgres(?:ql)?\b', 'Firebase': r'\bfirebase\b', 'Symfony': r'\bsymfony\b',
    'Docker': r'\bdocker\b',
}
MINOR = {'Docker', 'PostgreSQL', 'JavaScript'}

INTERNSHIP = r'\bstag|\bpfe\b|\bintern(?:s|ship|ships)?\b|fin d.[ée]tudes'
COMPUTING = (r'd[ée]velop\w*[ -](?:web|mobile|logiciel|full|front|back|d.app|app|java|php|python|informatique|jeu)|d[ée]veloppeu|développeur'
             r'|web|mobile|full[ -]?stack|front[ -]?end|back[ -]?end|logiciel|software|informatique|computer'
             r'|\bia\b|\bai\b|intelligence artificielle|artificial intelligence|machine learning|deep learning|\bllm\b|\bnlp\b|agentic'
             r'|\bdata\b|devops|cloud|cyber|\bgame|jeux? vid|\bodoo\b|\berp\b|\.net\b|react|angular|node|java|python|php|flutter'
             r'|chatbot|rag\b')
# Count only when the offer also names one of the main technologies
MAYBE = r'application|platform|plateforme|portal|portail|management system|automation|\bui\b|\bux\b|kanban'
NOT_COMPUTING = (r'marketing|commercial|business develop|ressources humaines|\brh\b|comptab|financ|finance|juridi|vente|sales'
                 r'|communication|community|content|contenu|r[ée]seaux sociaux|branding|embarqu|embedded|\bfpga\b|\brf\b|antenna|power management'
                 r'|acoustic|m[ée]cani|[ée]lectri|[ée]lectroni|automatisme|g[ée]nie civil|robot|logisti|qualit[ée]|t[ée]l[ée]com|voyage|touris|commerce|graphi|hydrauli|simulink|matlab|\b3d\b|\bexcel\b|socket|innovation'
                 r'|g[ée]nie industriel|\bseo\b|\baudit\b|stm32|qhse|contr[ôo]le de gestion|quality management|energy meter|\btax\b')
# Work from home all the time, as opposed to some days
FULL_REMOTE = (r'(?:100 ?%|fully|full|enti[èe]rement|totalement|compl[èe]tement)[ -](?:en |[àa] )?(?:remote|t[ée]l[ée]travail|distance)'
               r'|t[ée]l[ée]travail (?:complet|total|[àa] 100)|remote from anywhere|work from anywhere')
COUNTRIES = {'FR': 'France', 'KR': 'South Korea', 'MA': 'Morocco', 'DE': 'Germany', 'BE': 'Belgium', 'CH': 'Switzerland', 'CA': 'Canada',
             'US': 'the United States', 'GB': 'the United Kingdom', 'AE': 'the United Arab Emirates', 'LU': 'Luxembourg', 'IT': 'Italy', 'ES': 'Spain'}
# The applicant pays: not an internship
FEES = r'[àa] la charge du candidat|frais (?:de certification|d.inscription|de dossier)|(?:registration|application|training|certification) fee'
PARTLY_REMOTE = r'\bhybrid|on-?site|pr[ée]sentiel|vor ort|\d ?(?:jours?|days?)[^.\n]{0,30}(?:semaine|week|t[ée]l[ée]travail|remote)'
WRONG_KIND = r"stage d.[ée]t[ée]|summer|alternance|ouvrier|initiation|\bcdi\b|\bcivp\b|formateur|\bbts\b|\bbtp\b"


def get(url):
    parts = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=~")))
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; offer-list-updater)'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8', 'replace')


def text(markup):
    markup = re.sub(r'<(?:li|p|br|h\d|div)\b[^>]*>', '\n', markup)
    lines = html.unescape(re.sub(r'<[^>]+>', ' ', markup)).splitlines()
    return '\n'.join(filter(None, (re.sub(r'\s+', ' ', l).strip() for l in lines)))


def plain(s):
    s = unicodedata.normalize('NFKD', s.lower())
    return re.sub(r'[^a-z0-9]+', ' ', ''.join(c for c in s if not unicodedata.combining(c))).strip()


def listing(site):
    """Offer addresses of a site, newest first, limited to what looks like a computing internship."""
    index, prefix = SOURCES[site]
    source = get(index)
    if site == 'Stage.tn':
        urls = [html.unescape(u).strip() for u in re.findall(r'<item>.*?<link>(.*?)</link>', source, re.S)]
        if not urls:
            raise ValueError('empty feed')
        return urls  # its pages are few, and titles there often leave out "stage"
    rows = re.findall(r'<loc>\s*([^<]+?)\s*</loc>(?:\s*<lastmod>([^<]*))?', source)
    if not rows:
        raise ValueError('empty sitemap')
    oldest = (dt.date.today() - dt.timedelta(days=MAX_AGE_DAYS)).isoformat()
    keep = []
    for loc, modified in sorted(rows, key=lambda r: r[1], reverse=True):
        url = html.unescape(loc)
        name = urllib.parse.unquote(url[len(prefix):]).replace('-', ' ')
        if not url.startswith(prefix) or '/' in name.strip('/').lstrip('0123456789/') or (modified and modified < oldest):
            continue
        # Hi Talents lists only internships, so the word may be missing there
        if (site == 'Hi Talents' or re.search(INTERNSHIP, name)) and right_topic(name, True):
            keep.append(url)
    return keep


def right_topic(title, maybe):
    """`maybe`: accept vague titles such as "management platform"."""
    title = title.lower()
    return bool(re.search(f'{COMPUTING}|{MAYBE}' if maybe else COMPUTING, title)) and not re.search(NOT_COMPUTING, title) and not re.search(WRONG_KIND, title)


def posting(page):
    """The JobPosting block of an offer page, or None."""
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        for node in data if isinstance(data, list) else data.get('@graph', [data]):
            if isinstance(node, dict) and node.get('@type') == 'JobPosting':
                return node
    return None


def end_date(job):
    m = re.match(r'\d{4}-\d{2}-\d{2}', str(job.get('validThrough') or ''))
    return m[0] if m else None


def place(job):
    """(city, country code)"""
    loc = job.get('jobLocation') or {}
    loc = loc[0] if isinstance(loc, list) and loc else loc
    addr = loc.get('address', {}) if isinstance(loc, dict) else {}
    if not isinstance(addr, dict):
        return str(addr), ''
    country = addr.get('addressCountry') or ''
    country = country.get('name', '') if isinstance(country, dict) else country
    return html.unescape(str(addr.get('addressLocality') or addr.get('addressRegion') or 'Tunisia')), str(country)


def build(site, url, job, today, checked=False):
    """Turn a posting into an app offer, or return None when it does not fit.

    `checked`: the topic was already accepted by the caller."""
    title = re.sub(r'\s+', ' ', html.unescape(html.unescape(job.get('title') or ''))).strip()
    body = text(html.unescape(job.get('description') or ''))
    low = f'{title}\n{body}'.lower()
    company = html.unescape((job.get('hiringOrganization') or {}).get('name') or '').strip()
    city, country = place(job)
    if not title or not company:
        return None
    abroad = bool(country) and country.upper() not in ('TN', 'TUNISIA', 'TUNISIE')
    # Sites also set TELECOMMUTE for two days a week at home, so the text has the last word
    full_remote = re.search(FULL_REMOTE, low) or (job.get('jobLocationType') == 'TELECOMMUTE' and not re.search(PARTLY_REMOTE, low))
    if abroad and not (re.search(FULL_REMOTE, low) or (full_remote and city == 'Tunisia')):
        return None  # no travel: entirely from home, in its own words or with no office city given
    if abroad:
        city = f'Fully remote, company in {COUNTRIES.get(country.upper(), country)}'
    if 'INTERN' not in str(job.get('employmentType') or '').upper() and not re.search(INTERNSHIP, low):
        return None

    if re.search(FEES, low):
        return None

    skills = [name for name, rx in SKILLS.items() if re.search(rx, low)]
    main = [s for s in skills if s not in MINOR]
    if not checked and not right_topic(title, bool(main)):
        return None
    fit = 3 if len(main) >= 2 else 2 if main else 1

    english = len(re.findall(r'\b(the|and|with|for)\b', low)) > len(re.findall(r'\b(le|la|les|des|et|pour)\b', low))
    unpaid = re.search(r'non[ -](?:rémunéré|indemnisé)|unpaid', low)
    paid = not unpaid and re.search(r'rémunéré|rémunération|indemni|\bpaid\b|gratification|stipend', low)
    host = urllib.parse.urlsplit(url).netloc.removeprefix('www.')
    email = next((e for e in re.findall(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', body) if not e.lower().endswith(host)), None)
    summary = next((l for l in body.splitlines() if len(l) > 60), body.replace('\n', ' '))
    if len(summary) > 220:
        summary = summary[:220].rsplit(' ', 1)[0] + '…'

    if email:
        ref = re.search(r'\b(?:r[ée]f(?:[ée]rence)?|ref)\b[ .:n°]*([A-Z0-9][\w/-]{2,})', body)
        subject = ('PFE internship 2027' if english else 'Candidature PFE 2027') + f' – {title}'
        if ref:
            subject += f' – {ref[1]}'
        apply = {'t': 'mail', 'to': email, 'subject': subject + ' – {name}'}  # the app fills in the name
    else:
        apply = {'t': 'link', 'url': url, 'label': f'Apply on {site}'}

    slug = plain(urllib.parse.unquote(url.split('/', 3)[3])).replace(' ', '-')
    remote = job.get('jobLocationType') == 'TELECOMMUTE' or re.search(r'télétravail|\bremote\b|à distance|hybrid', low)
    return {
        'id': f'{plain(site).replace(" ", "")}-{slug}'[:120], 'auto': True, 'site': site, 'added': today, 'lst': True,
        'co': company, 'title': title, 'city': city + ('' if abroad else ', fully remote' if full_remote else ', remote possible' if remote else ''),
        'country': 'International' if abroad else 'Tunisia',
        'pay': 'Paid, check the offer' if paid else 'Unpaid' if unpaid else 'Pay not stated',
        'payKind': 'paid' if paid else 'unknown', 'fit': fit, 'stack': ', '.join(skills) or 'See the offer',
        'skills': main + [s for s in skills if s in MINOR], 'why': summary, 'apply': apply, 'src': url,
        'lang': 'en' if english else 'fr', 'dur': 'see the offer', 'start': 'see the offer',
        'deadline': end_date(job), 'note': None, 'own': False, 'noletter': False,
    }


def himalayas(today):
    """Fully remote computing internships open to people living in Tunisia, or None when the API fails."""
    jobs = {}
    try:
        for page in range(1, 11):
            found = json.loads(get(f'{HIMALAYAS}?employment_type=Intern&country=TN&page={page}'))['jobs']
            if not found:
                break
            jobs.update((j['guid'], j) for j in found)
            time.sleep(1)
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, KeyError) as e:
        print(f'Himalayas: unavailable ({e})')
        return None
    offers = []
    for j in jobs.values():
        title = re.sub(r'\s+', ' ', html.unescape(j['title'])).strip()
        body = text(html.unescape(j.get('description') or ''))
        low = f'{title}\n{body}'.lower()
        english = len(re.findall(r'\b(?:the|and|with|for)\b', low))
        french = len(re.findall(r'\b(?:le|la|les|des|et|pour)\b', low))
        german = len(re.findall(r'\b(?:und|der|die|das|mit)\b', low))
        software = re.search(r'software|developer|d[ée]veloppeu', title.lower()) and not re.search(WRONG_KIND, title.lower())
        end = dt.datetime.fromtimestamp(j['expiryDate'], dt.timezone.utc).date().isoformat()
        if (not (software or right_topic(title, False)) or german > max(english, french) or end < today
                or re.search(PARTLY_REMOTE, low) or re.search(r'enrolled in a ph\.?d|ph\.?d (?:student|candidate|intern)', low)):
            continue
        offer = build('Himalayas', j['applicationLink'], {
            'title': title, 'description': j.get('description'), 'employmentType': 'INTERN', 'jobLocationType': 'TELECOMMUTE',
            'hiringOrganization': {'name': j['companyName']}, 'validThrough': end}, today, checked=True)
        if not offer:
            continue
        only_here = j.get('locationRestrictions') == ['Tunisia']
        offer.update(id=f"himalayas-{plain(j['guid'].split('/companies/')[-1]).replace(' ', '-')}"[:120],
                     city='Fully remote, Tunisia' if only_here else 'Fully remote',
                     country='Tunisia' if only_here else 'International', src=j['guid'],
                     apply={'t': 'link', 'url': j['applicationLink'], 'label': 'Apply on Himalayas'})
        if j.get('minSalary'):
            period = {'hourly': 'hour', 'weekly': 'week', 'fortnightly': 'two weeks', 'monthly': 'month'}.get(j.get('salaryPeriod'), 'year')
            offer.update(pay=f"From {j['minSalary']:,} {j.get('currency') or ''} per {period}".replace('  ', ' '), payKind='paid')
        offers.append(offer)
    return offers


def key(url):
    """Identity of an offer page. Tanitjobs and Keejob change the words of an address, not its number."""
    m = re.match(r'https://www\.(tanitjobs\.com/job|keejob\.com/offres-emploi)/(\d+)', url)
    return f'{m[1]}/{m[2]}' if m else url


def same_offer(a, b):
    """The same offer published on two sites: same company and mostly the same title words."""
    if plain(a['co']) != plain(b['co']):
        return False
    x, y = set(plain(a['title']).split()), set(plain(b['title']).split())
    return len(x & y) >= 0.6 * min(len(x), len(y))


def load(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def site_of(url):
    return next((s for s, (_, prefix) in SOURCES.items() if url.startswith(prefix)), None)


def main():
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    state = load(OUT, {'dates': {}, 'closed': [], 'seen': [], 'offers': []})
    known_auto = [o for o in state['offers'] if o.get('auto')]
    abroad = himalayas(today)
    if abroad is not None:  # the API gives the full list each time, so it replaces the old one
        since = {o['id']: o['added'] for o in known_auto}
        for o in abroad:
            o['added'] = since.get(o['id'], today)
        known_auto = [o for o in known_auto if o['site'] != 'Himalayas']
    picked = load(PICKED, {'offers': [], 'closed': []})
    bundled = load(BUNDLED, {})  # id -> {src, co}
    seen = set(state['seen'])
    known = {b['src'] for b in bundled.values()} | {o['src'] for o in known_auto}
    known_keys = {key(u) for u in known}

    def read(url):
        """('ok', job), ('gone', None) or ('error', None)."""
        time.sleep(PAUSE)
        try:
            job = posting(get(url))
            if job:
                return 'ok', job
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return 'gone', None
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
            pass
        return 'error', None

    def visit(site):
        """Read one site: its listing, its known offers and its new ones."""
        try:
            urls = listing(site)
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
            print(f'{site}: listing unavailable ({e})')
            urls = None
        new = [u for u in urls or [] if key(u) not in known_keys and u not in seen][:MAX_NEW_PAGES]
        pages = {u: read(u) for u in sorted(u for u in known if site_of(u) == site) + new}
        return urls, new, pages

    with ThreadPoolExecutor(WORKERS) as pool:
        visits = dict(zip(SOURCES, pool.map(visit, SOURCES)))
    if all(urls is None for urls, _, _ in visits.values()):
        sys.exit('No site could be read. Nothing was updated.')
    pages = {u: p for _, _, site_pages in visits.values() for u, p in site_pages.items()}

    # 1. Known offers: refresh end dates, note removals
    dates, closed = dict(state['dates']), set(state['closed'])
    for oid, b in bundled.items():
        status, job = pages.get(b['src'], ('error', None))
        if status == 'gone':
            closed.add(oid)
        elif status == 'ok':
            closed.discard(oid)
            if end_date(job):
                dates[oid] = end_date(job)
    offers = []
    for o in known_auto:
        status, job = pages.get(o['src'], ('error', None))
        if status == 'ok':
            o['deadline'] = end_date(job) or o['deadline']
        if status != 'gone' and (o['site'] == 'Himalayas' or right_topic(o['title'], o['fit'] > 1)) and (not o['deadline'] or o['deadline'] >= today):
            offers.append(o)

    # 2. New offers
    fresh, checked = [], set()
    for site, (_, new, _) in visits.items():
        for url in new:
            status, job = pages[url]
            if status == 'error':
                continue  # try again next time
            checked.add(url)
            offer = build(site, url, job, today) if job else None
            if offer and (not offer['deadline'] or offer['deadline'] >= today):
                fresh.append(offer)

    # An offer that ships in the app has its own pitch: skip copies of it on other sites
    bundled_companies = {(plain(b['co']), site_of(b['src'])) for b in bundled.values()}
    elsewhere = lambda o: any(co == plain(o['co']) and site != o['site'] for co, site in bundled_companies)
    added = 0
    # Direct email first among copies, then the best match
    for o in sorted(fresh, key=lambda o: (-o['fit'], o['apply']['t'] != 'mail')):
        if elsewhere(o) or any(same_offer(o, x) for x in offers):
            continue
        if sum(plain(x['co']) == plain(o['co']) for x in offers) < MAX_PER_COMPANY:
            offers.append(o)
            added += 1

    # 3. Fully remote offers from abroad
    offers += [o for o in abroad or [] if not any(same_offer(o, x) for x in offers)]

    # 4. Offers picked by hand, never listed twice
    listed = {key(x['src']) for x in offers + list(bundled.values())}
    by_hand = [o for o in picked['offers']
               if key(o['src']) not in listed and (not o.get('deadline') or o['deadline'] >= today)]

    # Forget seen pages once their site no longer lists them
    listed_now = {u for urls, _, _ in visits.values() for u in urls or []}
    down = {s for s, (urls, _, _) in visits.items() if urls is None}
    result = {
        'checked': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'sites': [s for s in SOURCES if s not in down] + (['Himalayas'] if abroad is not None else []),
        'dates': {k: v for k, v in dates.items() if k in bundled},
        'closed': sorted((closed & set(bundled)) | set(picked['closed'])),
        'offers': by_hand + offers,
        'seen': sorted(u for u in seen | checked if u in listed_now or site_of(u) in down),
    }
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    for site, (urls, new, site_pages) in visits.items():
        errors = sum(status == 'error' for status, _ in site_pages.values())
        print(f'{site}: {len(urls or [])} listed, {len(new)} new pages read, {errors} unreadable, '
              f'{sum(o["site"] == site for o in offers)} offers kept')
    print(f"Himalayas: {sum(o['site'] == 'Himalayas' for o in offers)} offers kept")
    print(f'{added} added, {len(offers)} automatic, {len(by_hand)} picked, {len(result["closed"])} closed')


if __name__ == '__main__':
    main()
