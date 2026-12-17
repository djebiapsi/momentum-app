# -*- coding: utf-8 -*-
"""
Service d'agrégation et de résumé des news
==========================================
Récupère les actualités financières via des flux RSS gratuits (Yahoo Finance par
ticker + flux marché global), puis produit un résumé trié par pertinence.

Le résumé est généré par une API LLM compatible OpenAI (par défaut GPT-4o-mini ;
DeepSeek/Gemini/OpenRouter via base_url + model). Garde-fous anti-surfacturation :
nombre d'articles borné, contenu tronqué, plafond de tokens en sortie. Sans clé API
ou en cas d'échec, on retombe sur un résumé heuristique (titres groupés) — jamais
d'erreur silencieuse bloquante qui empêcherait l'envoi du briefing.

Variables d'environnement : LLM_API_KEY, LLM_BASE_URL, LLM_MODEL.
"""

import os
import re
import html as html_lib
import logging
import requests

logger = logging.getLogger(__name__)

# Flux RSS marché global (gratuits, sans clé)
GLOBAL_FEEDS = [
    ('MarketWatch', 'http://feeds.marketwatch.com/marketwatch/topstories/'),
    ('CNBC', 'https://www.cnbc.com/id/100003114/device/rss/rss.html'),
]

# Flux RSS pour le digest d'actualités générales (7 jours / 2 fois par jour)
WORLD_DIGEST_FEEDS = [
    # Géopolitique / international
    ('BBC World',           'https://feeds.bbci.co.uk/news/world/rss.xml'),
    ('RFI Monde',           'https://www.rfi.fr/fr/rss'),
    ('Le Monde à la Une',   'https://www.lemonde.fr/rss/une.xml'),
    # Économie mondiale
    ('Le Monde Économie',   'https://www.lemonde.fr/economie/rss_full.xml'),
    ('Les Échos',           'https://www.lesechos.fr/rss/rss_quotidien.xml'),
    # Écologie / environnement
    ('Le Monde Planète',    'https://www.lemonde.fr/planete/rss_full.xml'),
    ('Guardian Environment','https://www.theguardian.com/environment/rss'),
    ('BBC Science & Env.',  'https://feeds.bbci.co.uk/news/science_and_environment/rss.xml'),
    # Politique française
    ('Le Monde Politique',  'https://www.lemonde.fr/politique/rss_full.xml'),
    ('France Info',         'https://www.francetvinfo.fr/titres.rss'),
    # Événements majeurs / culture / sciences
    ('Le Monde Société',    'https://www.lemonde.fr/societe/rss_full.xml'),
    ('France Info Sport',   'https://www.francetvinfo.fr/sports.rss'),
]

# Flux RSS dédiés au digest Tech & IA (envoyé séparément à 10h)
TECH_IA_FEEDS = [
    # Intelligence Artificielle & Machine Learning
    ('Hugging Face Blog',   'https://huggingface.co/blog/feed.xml'),
    ('Google Research',     'https://blog.research.google/feeds/posts/default?alt=rss'),
    ('Towards Data Science','https://towardsdatascience.com/feed'),
    ('KDnuggets',           'https://www.kdnuggets.com/feed'),
    # Data Engineering & Architecture Logicielle
    ('Martin Fowler',       'https://martinfowler.com/feed.atom'),
    ('InfoQ Architecture',  'https://feed.infoq.com/Architecture/news'),
    ('Netflix TechBlog',    'https://netflixtechblog.com/feed'),
    # Software Engineering & Dev
    ('Hacker News',         'https://news.ycombinator.com/rss'),
    ('GitHub Engineering',  'https://github.blog/category/engineering/feed/'),
    ('Developpez.com',      'https://www.developpez.com/index/rss'),
    # Veille Tech & Culture Geek (FR/EN)
    ('TechCrunch',          'https://techcrunch.com/feed/'),
    ('The Verge / Tech',    'https://www.theverge.com/tech/rss/index.xml'),
    ('Le Monde Pixels',     'https://www.lemonde.fr/pixels/rss_full.xml'),
    ('Korben',              'https://korben.info/feed'),
]

# Flux tech africains pour la sous-partie « Afrique » de chaque thème du digest Tech.
# Sélection orientée qualité : rédactions éditoriales reconnues (enquêtes, analyses,
# données de financement), classées par fiabilité décroissante. Écartés : sites surtout
# composés de communiqués (TechAfrica News, Afrique IT News, Digital Business Africa)
# et flux morts/cassés (Disrupt Africa figé en 2024, Jeune Afrique, Techpoint, Ecofin).
AFRICA_TECH_FEEDS = [
    ('TechCabal',           'https://techcabal.com/feed/'),
    ('Benjamin Dada',       'https://www.benjamindada.com/rss/'),
    ('TechCentral (ZA)',    'https://techcentral.co.za/feed/'),
    ('Africa: The Big Deal','https://thebigdeal.substack.com/feed'),
    ('Launch Base Africa',  'https://launchbaseafrica.com/feed/'),
    ('CIO Mag',             'https://cio-mag.com/feed/'),
]
AFRICA_MAX_AGE_DAYS = 7   # les flux africains publient moins : on écarte les articles périmés

_TECH_DIGEST_SYSTEM = (
    "Tu es un expert en technologie, data engineering, IA et software engineering. "
    "Tu rédiges TOUJOURS et EXCLUSIVEMENT en français, même si les sources sont en anglais. "
    "Ton style est synthétique et précis, orienté praticien : tu mets en avant les implications "
    "concrètes (nouveaux outils, changements d'architecture, sorties de modèles, bonnes pratiques)."
)

_TECH_DIGEST_USER_TPL = """\
Voici {n} articles tech récents issus de sources spécialisées.

{articles}

Les articles marqués « · AFRIQUE » proviennent de médias tech africains : ils sont réservés \
aux sous-parties Afrique, les autres alimentent les puces principales.

Rédige un digest Tech & IA structuré en exactement 4 sections. Chaque section contient 3 à 5 puces \
de 1 à 2 phrases, puis une sous-partie `### 🌍 Afrique` de 1 à 3 puces sur l'actualité africaine \
propre à ce thème (pays et acteurs cités). Commence chaque puce par un **mot-clé ou outil en gras**.

## 🤖 IA & Machine Learning
Nouveaux modèles, benchmarks, recherche, LLM, computer vision, agents IA.
### 🌍 Afrique

## 🛠️ Data Engineering & Architecture
Pipelines de données, bases de données, cloud, data centers, patterns d'architecture, MLOps.
### 🌍 Afrique

## 💻 Software Engineering & Dev
Outils, frameworks, langages, bonnes pratiques, open source notable.
### 🌍 Afrique

## 🌐 Tech & Culture
Industrie tech, produits, startups et levées de fonds, télécoms, fintech, cybersécurité, régulation.
### 🌍 Afrique

Exigence de qualité : privilégie les faits vérifiables et chiffrés (montants, dates, acteurs) \
issus d'articles de fond ; ignore les communiqués promotionnels, contenus sponsorisés, \
nominations et événements sans portée. Ne place jamais un article dans un thème qui ne lui \
correspond pas : si aucun article africain ne convient à un thème, écris une seule puce \
« Pas d'actualité africaine notable sur ce thème. » plutôt que de forcer.

Traduis systématiquement les termes techniques quand un équivalent français courant existe. \
Rédige entièrement en français.\
"""

_DIGEST_SYSTEM = (
    "Tu es rédacteur d'un digest d'actualités quotidien haut de gamme, francophone. "
    "Tu rédiges TOUJOURS et EXCLUSIVEMENT en français, même si les sources sont en anglais. "
    "Ton style est celui d'une newsletter de qualité : factuel, synthétique, vivant."
)

_DIGEST_USER_TPL = """\
Voici {n} articles d'actualité récents provenant de sources internationales.

{articles}

Rédige un digest structuré en exactement 6 sections. Chaque section contient 3 à 4 puces de \
1 à 2 phrases. Commence chaque puce par un **mot-clé en gras**.»

## 🌍 Géopolitique
Tensions internationales, conflits, diplomatie, relations entre États.

## 📊 Économie mondiale
Banques centrales, inflation, marchés, commerce international, grandes entreprises.

## 🌱 Écologie
Climat, biodiversité, énergie, catastrophes naturelles, législation environnementale.

## 🇫🇷 Politique française
Gouvernement, Assemblée nationale, partis, réformes, actualité politique.

## 🤖 Data & Software Engineering
Open source, data engineering, data science, MLOps, architecture logicielle.

## ⚡ Événements majeurs
Science, technologie, sports, culture, faits marquants de la journée.

Traduis systématiquement les informations anglophones. Rédige entièrement en français.\
"""


class NewsService:
    def __init__(self, api_key=None, base_url=None, model=None, timeout=60):
        # Client LLM compatible OpenAI (GPT-4o-mini par défaut ; DeepSeek/Gemini/
        # OpenRouter fonctionnent en changeant base_url + model). Si aucune clé n'est
        # fournie, on retombe directement sur le résumé heuristique.
        self.api_key = api_key or os.environ.get('LLM_API_KEY', '')
        self.base_url = (base_url or os.environ.get('LLM_BASE_URL', 'https://api.openai.com/v1')).rstrip('/')
        self.model = model or os.environ.get('LLM_MODEL', 'gpt-4o-mini')
        self.timeout = timeout
        # Récupération du corps des articles (best-effort). Désactivable via env.
        self.fetch_articles = os.environ.get('NEWS_FETCH_ARTICLES', '1') not in ('0', 'false', 'False')

    # ------------------------------------------------------------------
    # Récupération RSS
    # ------------------------------------------------------------------
    def fetch_news(self, tickers, max_per_ticker=3, global_max=5):
        """
        Agrège les news par ticker + marché global.
        Returns: [{'title','link','published','source','ticker'}] dédupliqué, trié.
        """
        try:
            import feedparser
        except ImportError:
            logger.error('feedparser non installé — news désactivées')
            return []

        items, seen = [], set()

        def _add(entry, source, ticker):
            title = (getattr(entry, 'title', '') or '').strip()
            if not title:
                return
            key = title.lower()
            if key in seen:
                return
            seen.add(key)
            published = getattr(entry, 'published', '') or getattr(entry, 'updated', '')
            # Description / résumé fourni par le flux RSS (souvent un extrait de l'article)
            desc = getattr(entry, 'summary', '') or getattr(entry, 'description', '')
            items.append({
                'title': title,
                'link': getattr(entry, 'link', ''),
                'published': published,
                'published_parsed': getattr(entry, 'published_parsed', None),
                'source': source,
                'ticker': ticker,
                'summary': self._strip_html(desc)[:600],
            })

        # News par ticker (Yahoo Finance)
        for t in (tickers or []):
            url = f'https://feeds.finance.yahoo.com/rss/2.0/headline?s={t}&region=US&lang=en-US'
            try:
                feed = feedparser.parse(url)
                for entry in feed.entries[:max_per_ticker]:
                    _add(entry, 'Yahoo Finance', t)
            except Exception as e:
                logger.warning('fetch_news: échec RSS %s (%s)', t, e)

        # News marché global
        for source, url in GLOBAL_FEEDS:
            try:
                feed = feedparser.parse(url)
                for entry in feed.entries[:global_max]:
                    _add(entry, source, None)
            except Exception as e:
                logger.warning('fetch_news: échec RSS %s (%s)', source, e)

        # Tri par date décroissante (les entrées sans date passent à la fin)
        items.sort(key=lambda x: x['published_parsed'] or (0,), reverse=True)
        for it in items:
            it.pop('published_parsed', None)
        return items

    # ------------------------------------------------------------------
    # Extraction du contenu des articles
    # ------------------------------------------------------------------
    @staticmethod
    def _strip_html(text):
        """Retire les balises HTML et décode les entités → texte brut compact."""
        if not text:
            return ''
        text = re.sub(r'(?is)<(script|style).*?</\1>', ' ', text)
        text = re.sub(r'(?s)<[^>]+>', ' ', text)
        text = html_lib.unescape(text)
        return re.sub(r'\s+', ' ', text).strip()

    def _fetch_article(self, url, max_chars=1800):
        """
        Extrait le corps d'un article via trafilatura (suppression du boilerplate :
        menus, pubs, légendes). Renvoie '' si trafilatura est absent ou en cas
        d'échec → l'appelant retombe alors sur la description RSS.
        """
        if not url:
            return ''
        try:
            import trafilatura
        except ImportError:
            return ''  # dépendance absente → on utilisera la description RSS
        try:
            downloaded = trafilatura.fetch_url(url)
            if not downloaded:
                return ''
            text = trafilatura.extract(downloaded, include_comments=False,
                                       include_tables=False, favor_precision=True) or ''
            return re.sub(r'\s+', ' ', text).strip()[:max_chars]
        except Exception as e:
            logger.debug('Article non récupéré (%s): %s', url, e)
            return ''

    def _enrich_content(self, news_items, limit=8):
        """
        Complète chaque item avec un champ 'content' = corps de l'article si
        disponible, sinon la description RSS. Limité aux `limit` premiers items
        pour borner le temps du briefing.
        """
        for i, it in enumerate(news_items):
            content = ''
            if self.fetch_articles and i < limit:
                content = self._fetch_article(it.get('link', ''))
            if not content:
                content = it.get('summary', '')
            it['content'] = content
        return news_items

    # ------------------------------------------------------------------
    # Résumé via API LLM (compatible OpenAI) avec garde-fous de coût
    # ------------------------------------------------------------------

    # Plafonds anti-surfacturation (bornent la taille de chaque appel)
    MAX_GLOBAL = 5             # articles marché global envoyés au modèle
    MAX_PER_TICKER = 2         # articles par position envoyés au modèle
    MAX_FETCH_ARTICLES = 10    # nb d'articles dont on récupère le corps complet
    MAX_CONTENT_CHARS = 900    # contenu max par article
    MAX_OUTPUT_TOKENS = 1500    # plafond de tokens générés

    def summarize(self, news_items, context='', tickers=None):
        """
        Produit un résumé en français : une partie marché global + une partie par
        position du portefeuille (si `tickers` fourni). Basé sur le contenu des
        articles. Retombe sur l'heuristique si aucune clé API ou si l'appel échoue.
        """
        if not news_items:
            return "Aucune actualité notable récupérée."

        self._enrich_content(news_items, limit=self.MAX_FETCH_ARTICLES)
        if self.api_key:
            summary = self._summarize_api(news_items, context, tickers)
            if summary:
                return summary
        return self._summarize_fallback(news_items)

    def _select_articles(self, news_items, tickers):
        """
        Sélectionne les articles envoyés au modèle en garantissant la couverture
        de chaque position : jusqu'à MAX_PER_TICKER par ticker + MAX_GLOBAL globaux.
        Borne le coût tout en assurant un résumé par action.
        """
        tickers = [t.upper() for t in (tickers or [])]
        per_ticker, globals_ = {}, []
        for it in news_items:
            tk = (it.get('ticker') or '').upper()
            if tk and tk in tickers:
                per_ticker.setdefault(tk, [])
                if len(per_ticker[tk]) < self.MAX_PER_TICKER:
                    per_ticker[tk].append(it)
            elif not tk:
                if len(globals_) < self.MAX_GLOBAL:
                    globals_.append(it)
        # Ordre : global d'abord, puis par ticker (ordre du portefeuille)
        selected = list(globals_)
        for tk in tickers:
            selected.extend(per_ticker.get(tk, []))
        return selected, [tk for tk in tickers if per_ticker.get(tk)]

    def _build_messages(self, news_items, context, tickers=None):
        """Construit les messages (system + user) en bornant la taille (coût)."""
        selected, covered = self._select_articles(news_items, tickers)
        blocks = []
        for it in selected:
            tag = it.get('ticker') or 'MARCHÉ'
            body = (it.get('content') or it.get('summary') or '').strip()[:self.MAX_CONTENT_CHARS]
            block = f"[{tag}] {it['title']} (source: {it['source']})"
            if body:
                block += f"\nContenu: {body}"
            blocks.append(block)
        articles = "\n\n".join(blocks) if blocks else "(aucun article)"

        portfolio = [t.upper() for t in (tickers or [])]
        positions_line = (
            f"Actions de mon portefeuille : {', '.join(portfolio)}.\n" if portfolio else ""
        )

        system_msg = (
            "Tu es un analyste financier francophone. Tu réponds TOUJOURS et "
            "EXCLUSIVEMENT en français, quelle que soit la langue des sources. "
            "Tu ne dois écrire aucune phrase en anglais : traduis tout en français."
        )
        user_msg = (
            f"Voici des articles d'actualité financière récents"
            f"{(' — contexte: ' + context) if context else ''}.\n"
            f"{positions_line}\n"
            f"{articles}\n\n"
            "À partir du CONTENU de ces articles (pas seulement des titres), rédige "
            "en français un résumé structuré en DEUX sections :\n\n"
            "## Marché global\n"
            "4 à 6 puces synthétisant ce qui compte pour un investisseur momentum passif "
            "(tendances de fond, risques macro, mouvements majeurs, signes de stress).\n\n"
            "## Mes positions\n"
            "Une puce par action du portefeuille ci-dessus, commençant par le ticker "
            "en gras. Si l'action a des news pertinentes, donne 1 à 2 phrases de synthèse "
            "(résultats, annonces, mouvement notable). Si elle n'a aucune news pertinente, "
            "écris juste « pas d'actualité notable. » après le ticker. N'invente jamais "
            "d'information.\n\n"
            "Ignore le bruit (clickbait, news mineures). Sois factuel et concis. "
            "Rédige intégralement en français."
        )
        return system_msg, user_msg

    def _summarize_api(self, news_items, context, tickers=None):
        """Appel à l'API LLM (compatible OpenAI /chat/completions)."""
        system_msg, user_msg = self._build_messages(news_items, context, tickers)
        try:
            r = requests.post(
                f'{self.base_url}/chat/completions',
                headers={'Authorization': f'Bearer {self.api_key}',
                         'Content-Type': 'application/json'},
                json={
                    'model': self.model,
                    'temperature': 0.2,
                    'max_tokens': self.MAX_OUTPUT_TOKENS,
                    'messages': [
                        {'role': 'system', 'content': system_msg},
                        {'role': 'user', 'content': user_msg},
                    ],
                },
                timeout=self.timeout,
            )
            r.raise_for_status()
            data = r.json()
            text = (data['choices'][0]['message']['content'] or '').strip()
            usage = data.get('usage', {})
            if usage:
                logger.info('LLM news: %s tokens (in=%s, out=%s)',
                            usage.get('total_tokens'), usage.get('prompt_tokens'),
                            usage.get('completion_tokens'))
            return text or None
        except Exception as e:
            logger.warning('API LLM indisponible, fallback heuristique (%s)', e)
            return None

    # ------------------------------------------------------------------
    # DIGEST MONDE (flux multi-thèmes, indépendant des positions)
    # ------------------------------------------------------------------

    def fetch_digest_news(self, max_per_feed=5):
        """
        Agrège des articles depuis les flux RSS du digest monde.
        Returns: [{'title','link','published','source','summary'}]
        """
        try:
            import feedparser
        except ImportError:
            logger.error('feedparser non installé — digest impossible')
            return []

        items, seen = [], set()

        def _add(entry, source):
            title = (getattr(entry, 'title', '') or '').strip()
            if not title or title.lower() in seen:
                return
            seen.add(title.lower())
            desc = getattr(entry, 'summary', '') or getattr(entry, 'description', '')
            items.append({
                'title': title,
                'link': getattr(entry, 'link', ''),
                'published': getattr(entry, 'published', '') or '',
                'published_parsed': getattr(entry, 'published_parsed', None),
                'source': source,
                'ticker': None,
                'summary': self._strip_html(desc)[:800],
            })

        for source, url in WORLD_DIGEST_FEEDS:
            try:
                feed = feedparser.parse(url)
                for entry in feed.entries[:]:
                    _add(entry, source)
            except Exception as e:
                logger.warning('fetch_digest_news: échec RSS %s (%s)', source, e)

        items.sort(key=lambda x: x['published_parsed'] or (0,), reverse=True)
        for it in items:
            it.pop('published_parsed', None)
        logger.info('fetch_digest_news: %d articles récupérés', len(items))
        return items

    def summarize_digest(self, news_items):
        """
        Génère le résumé structuré en 6 thèmes (géopolitique, économie, écologie,
        politique française, événements majeurs, data & software engineering) via LLM ou heuristique.
        Returns: str (markdown)
        """
        if not news_items:
            return "Aucune actualité récupérée pour cette édition."

        self._enrich_content(news_items, limit=min(15, len(news_items)))

        if self.api_key:
            blocks = []
            for it in news_items[:20]:
                body = (it.get('content') or it.get('summary') or '').strip()[:self.MAX_CONTENT_CHARS]
                block = f"[{it['source']}] {it['title']}"
                if body:
                    block += f"\n{body}"
                blocks.append(block)
            articles_text = "\n\n".join(blocks)
            user_msg = _DIGEST_USER_TPL.format(n=len(blocks), articles=articles_text)
            try:
                r = requests.post(
                    f'{self.base_url}/chat/completions',
                    headers={'Authorization': f'Bearer {self.api_key}',
                             'Content-Type': 'application/json'},
                    json={
                        'model': self.model,
                        'temperature': 0.25,
                        'max_tokens': 3000,
                        'messages': [
                            {'role': 'system', 'content': _DIGEST_SYSTEM},
                            {'role': 'user',   'content': user_msg},
                        ],
                    },
                    timeout=self.timeout,
                )
                r.raise_for_status()
                text = (r.json()['choices'][0]['message']['content'] or '').strip()
                if text:
                    return text
            except Exception as e:
                logger.warning('summarize_digest: API LLM échec (%s) — fallback', e)

        # Fallback heuristique : liste brute des 15 premiers titres
        lines = ['## Sélection d\'articles du jour\n']
        for it in news_items[:15]:
            lines.append(f"- **{it['source']}** — {it['title']}")
        return '\n'.join(lines)

    # ------------------------------------------------------------------
    # DIGEST TECH & IA (flux spécialisés, envoyé uniquement à 10h)
    # ------------------------------------------------------------------

    def fetch_tech_digest_news(self, max_per_feed=3):
        """
        Agrège les articles depuis TECH_IA_FEEDS (region 'monde') et
        AFRICA_TECH_FEEDS (region 'afrique', articles de plus de
        AFRICA_MAX_AGE_DAYS jours écartés).
        Limite à max_per_feed par source pour contrôler le volume.
        Returns: [{'title','link','published','source','summary','region','rank'}]
        """
        try:
            import feedparser
        except ImportError:
            logger.error('feedparser non installé — tech digest impossible')
            return []

        import calendar
        import time as _time

        items, seen = [], set()
        min_ts = _time.time() - AFRICA_MAX_AGE_DAYS * 86400

        def _add(entry, source, region, rank):
            title = (getattr(entry, 'title', '') or '').strip()
            if not title or title.lower() in seen:
                return False
            parsed = getattr(entry, 'published_parsed', None)
            if region == 'afrique' and parsed and calendar.timegm(parsed) < min_ts:
                return False
            seen.add(title.lower())
            desc = getattr(entry, 'summary', '') or getattr(entry, 'description', '')
            items.append({
                'title': title,
                'link': getattr(entry, 'link', ''),
                'published': getattr(entry, 'published', '') or '',
                'published_parsed': parsed,
                'source': source,
                'summary': self._strip_html(desc)[:800],
                'region': region,
                'rank': rank,   # ordre de la source dans sa liste = niveau de fiabilité
            })
            return True

        for feeds, region in ((TECH_IA_FEEDS, 'monde'), (AFRICA_TECH_FEEDS, 'afrique')):
            for rank, (source, url) in enumerate(feeds):
                try:
                    feed = feedparser.parse(url)
                    count = 0
                    for entry in feed.entries:
                        if count >= max_per_feed:
                            break
                        if _add(entry, source, region, rank):
                            count += 1
                except Exception as e:
                    logger.warning('fetch_tech_digest_news: échec RSS %s (%s)', source, e)

        items.sort(key=lambda x: x['published_parsed'] or (0,), reverse=True)
        for it in items:
            it.pop('published_parsed', None)
        n_af = sum(1 for it in items if it['region'] == 'afrique')
        logger.info('fetch_tech_digest_news: %d articles récupérés (dont %d Afrique)',
                    len(items), n_af)
        return items

    def summarize_tech_digest(self, news_items):
        """
        Génère le résumé structuré en 4 thèmes tech via LLM ou heuristique.
        Returns: str (markdown)
        """
        if not news_items:
            return "Aucun article tech récupéré pour cette édition."

        monde   = [it for it in news_items if it.get('region') != 'afrique']
        afrique = [it for it in news_items if it.get('region') == 'afrique']
        # Afrique : sources les plus fiables d'abord, puis les plus récentes (tri stable)
        afrique.sort(key=lambda it: it.get('rank', 99))

        def _pick(pool, n, per_source):
            # Max `per_source` articles par source pour la diversité
            selected = []
            for it in pool:
                if len(selected) >= n:
                    break
                if sum(1 for s in selected if s['source'] == it['source']) < per_source:
                    selected.append(it)
            return selected

        sel_monde, sel_afrique = _pick(monde, 20, 3), _pick(afrique, 12, 3)
        self._enrich_content(sel_monde,   limit=min(12, len(sel_monde)))
        self._enrich_content(sel_afrique, limit=min(6, len(sel_afrique)))

        if self.api_key:
            blocks = []
            for it in sel_monde + sel_afrique:
                body = (it.get('content') or it.get('summary') or '').strip()[:self.MAX_CONTENT_CHARS]
                tag = f"{it['source']} · AFRIQUE" if it.get('region') == 'afrique' else it['source']
                block = f"[{tag}] {it['title']}"
                if body:
                    block += f"\n{body}"
                blocks.append(block)

            articles_text = "\n\n".join(blocks)
            user_msg = _TECH_DIGEST_USER_TPL.format(n=len(blocks), articles=articles_text)
            try:
                r = requests.post(
                    f'{self.base_url}/chat/completions',
                    headers={'Authorization': f'Bearer {self.api_key}',
                             'Content-Type': 'application/json'},
                    json={
                        'model': self.model,
                        'temperature': 0.2,
                        'max_tokens': 4500,
                        'messages': [
                            {'role': 'system', 'content': _TECH_DIGEST_SYSTEM},
                            {'role': 'user',   'content': user_msg},
                        ],
                    },
                    timeout=self.timeout,
                )
                r.raise_for_status()
                text = (r.json()['choices'][0]['message']['content'] or '').strip()
                if text:
                    return text
            except Exception as e:
                logger.warning('summarize_tech_digest: API LLM échec (%s) — fallback', e)

        # Fallback heuristique : titres par source
        lines = ['## Sélection Tech du jour\n']
        for it in sel_monde:
            lines.append(f"- **{it['source']}** — {it['title']}")
        if sel_afrique:
            lines.append('### 🌍 Afrique')
            for it in sel_afrique[:8]:
                lines.append(f"- **{it['source']}** — {it['title']}")
        return '\n'.join(lines)

    @staticmethod
    def _summarize_fallback(news_items):
        """Résumé sans LLM : regroupe par ticker/marché et liste les titres récents."""
        by_ticker, glob = {}, []
        for it in news_items:
            if it['ticker']:
                by_ticker.setdefault(it['ticker'], []).append(it['title'])
            else:
                glob.append(it['title'])

        lines = []
        if glob:
            lines.append("Marché global :")
            lines += [f"• {t}" for t in glob[:5]]
        for tk, titles in by_ticker.items():
            lines.append(f"\n{tk} :")
            lines += [f"• {t}" for t in titles[:3]]
        return "\n".join(lines) if lines else "Aucune actualité notable récupérée."
