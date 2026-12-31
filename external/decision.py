#!/usr/bin/env python3
"""Decision-scoring client: let a model choose between candidate actions.

The endpoint is a Gemini-style "decision" API: you send one text brief (and
optionally images) plus a set of questions of three kinds, and get back a
probability distribution per question:

* ``choice``  - pick one of 2..255 labelled options
* ``score``   - probability-weighted score over 2..255 ordered levels
* ``noul``    - yes/no probability

The brief we send is built from the sim's *traits*, needs, mood, buffs,
relationships, persona and recent memory, so the model decides "as that sim"
instead of following a fixed threshold table. Used by ``autopilot.py`` when
``routines.yaml`` enables the ``decision`` block, and runnable on its own:

    python external/decision.py --sim 720875380115243027
    python external/decision.py --sim 720875380115243027 --candidates eat,sleep,toilet
    python external/decision.py --text "..." --question "他该做什么？" --choices eat,sleep

Environment: S4_DECISION_URL (or GEMINI_DECISION_CUSTOM_URL), S4_DECISION_KEY,
S4_DECISION_MODEL, S4_DECISION_TIMEOUT.  No endpoint is hard-coded: the URL must
come from the environment, --url, routines.yaml or a local external/.decision_url file.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# The decision endpoint is deployment-specific, so it is never baked into the
# source.  S4_DECISION_URL is the generic name; GEMINI_DECISION_CUSTOM_URL (and
# the lower-case hyphenated spelling some setups use) are accepted as aliases.
URL_ENV_VARS = ('S4_DECISION_URL', 'GEMINI_DECISION_CUSTOM_URL', 'gemini-decision-custom-url')
URL_FILE = '.decision_url'
DEFAULT_MODEL = 'gemini-decision-1'
DEFAULT_TIMEOUT = 60.0
QUESTION_TYPES = ('choice', 'score', 'noul')
MAX_QUESTIONS = 1000
MAX_QUESTION_ID = 64
MAX_OPTIONS = 255
# Cloudflare in front of the endpoint rejects the default "Python-urllib" agent (error 1010).
USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/126.0 Safari/537.36')

RETRY_STATUSES = (429, 500, 502, 503, 504)

# Plumbing traits that say nothing about personality (mirrors the in-game filter).
NOISE_TRAIT_PREFIXES = ('GenderOptions_', 'Occult', 'Hidden_', 'RelExpectations_',
                        'Reputation_', 'SexualOrientation_', 'Handedness_', 'TURBODRIVER:',
                        'WickedWhims', 'Gender', 'Pregnancy', 'EssenceOf', 'WalkStyle',
                        'CivicPolicy_', 'isCustomGender', 'Fear_', 'Species_', 'Lifestyle',
                        'roBurky_')
NOISE_TRAIT_NAMES = ('youngAdult', 'teen', 'adult', 'elder', 'child', 'toddler', 'infant', 'baby')

NEED_LABELS = {
    'hunger': '饥饿', 'bladder': '如厕', 'hygiene': '卫生',
    'energy': '精力', 'social': '社交', 'fun': '娱乐',
}

ORIENTATION_LABELS = {
    'HETEROSEXUAL': '异性恋', 'HOMOSEXUAL': '同性恋',
    'BISEXUAL': '双性恋', 'NONE': '无性恋/无吸引',
}

# sims.sim_info.SimInfo.BodyBlendTypes names from appearance.physique.
PHYSIQUE_LABELS = {
    'HEAVY': '胖瘦', 'FIT': '健壮', 'LEAN': '纤细', 'BONY': '骨感',
    'PREGNANT': '孕肚', 'HIPS_WIDE': '胯宽', 'HIPS_NARROW': '胯窄',
    'WAIST_WIDE': '腰粗', 'WAIST_NARROW': '腰细',
}

# relationships[].labels tokens (see game_api._relationship_labels).
FAMILY_LABELS = {
    'brother_sister': '兄弟姐妹', 'halfsibling': '同父异母/同母异父的兄弟姐妹',
    'parent': '父母', 'son_or_daughter': '子女', 'grandchild': '孙辈',
    'grandparent': '祖辈', 'niece_nephew': '侄/甥', 'aunt_uncle': '叔伯姑姨',
    'stepchild': '继子女', 'stepparent': '继父母', 'cousin': '堂表亲',
    'spouse': '配偶', 'sibling': '兄弟姐妹', 'child': '子女', 'relative': '亲属',
}
FRIENDSHIP_LABELS = {
    'best_friends': '挚友', 'bff': '挚友', 'good_friends': '好朋友',
    'friend': '朋友', 'friends': '朋友', 'acquaintances': '认识',
    'acquaintance': '认识', 'neutral': '普通', 'disliked': '不喜欢',
    'enemy': '敌人', 'enemies': '敌人',
}
ROMANCE_LABELS = {
    'romantic_interest': '暧昧/有好感', 'soulmates': '灵魂伴侣',
    'its_awkward': '尴尬', 'acquaintances': '普通', 'disliked': '反感',
    'crush': '暗恋', 'enemies': '敌对',
}
ATTRACTION_LABELS = {
    'very_high': '极高', 'high': '高', 'medium': '中', 'low': '低',
    'very_low': '很低', 'none': '无', 'noticed_not_hot': '注意到但没感觉',
}
MILESTONE_LABELS = {
    'married': '已婚', 'engaged': '已订婚', 'woohoo': '发生过关系',
    'woohoo_recently': '最近发生过关系', 'first_kiss': '初吻',
    'fell_in_love': '坠入爱河', 'have_been_romantic': '曾恋爱',
    'have_been_friends': '曾是朋友', 'no_longer_friends': '已绝交',
    'target_cheated_with_actor': '对方与本人出轨',
}


class DecisionError(Exception):
    def __init__(self, message, status=None, code=None, body=None):
        Exception.__init__(self, message)
        self.message = message
        self.status = status
        self.code = code
        self.body = body


def meaningful_traits(raw):
    """Drop hidden/gender/occult/mod traits and strip the ``trait_`` prefix.

    Real personality traits are CamelCase single words (Creative, Lazy, ...);
    plumbing and mod traits almost always contain an underscore or start with
    a lower-case letter, so those are dropped as well.
    """
    out = []
    for item in raw or []:
        name = str(item or '')
        if name.lower().startswith('trait_'):
            name = name[len('trait_'):]
        if not name or name in NOISE_TRAIT_NAMES:
            continue
        if any(name.startswith(prefix) for prefix in NOISE_TRAIT_PREFIXES):
            continue
        if '_' in name or name[:1].islower():
            continue
        if name not in out:
            out.append(name)
    return out


def _read_key_file():
    """Local key file next to this script (gitignored), used when no env var is set."""
    try:
        with open(os.path.join(HERE, '.decision_key'), 'r', encoding='utf-8') as fh:
            return fh.read().strip()
    except OSError:
        return ''


def _read_url_file():
    """Local endpoint file next to this script (gitignored), used when no env var is set."""
    try:
        with open(os.path.join(HERE, URL_FILE), 'r', encoding='utf-8') as fh:
            return fh.read().strip()
    except OSError:
        return ''


def resolve_url(url=None):
    """Decision endpoint from explicit arg, environment, or local .decision_url file."""
    if url and str(url).strip():
        return str(url).strip()
    for name in URL_ENV_VARS:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return _read_url_file()


class DecisionClient(object):
    def __init__(self, url=None, api_key=None, model=DEFAULT_MODEL, timeout=None,
                 retries=2, backoff=1.5, sleep=time.sleep):
        self.url = resolve_url(url)
        if not self.url:
            raise DecisionError(
                'decision endpoint is not configured: set S4_DECISION_URL '
                '(or GEMINI_DECISION_CUSTOM_URL), pass --url, set decision.url in '
                'routines.yaml, or put the URL in external/%s' % URL_FILE)
        self.api_key = api_key or os.environ.get('S4_DECISION_KEY') or _read_key_file() or ''
        self.model = model or os.environ.get('S4_DECISION_MODEL') or DEFAULT_MODEL
        if timeout is None:
            try:
                timeout = float(os.environ.get('S4_DECISION_TIMEOUT') or DEFAULT_TIMEOUT)
            except ValueError:
                timeout = DEFAULT_TIMEOUT
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.backoff = float(backoff)
        self.sleep = sleep or time.sleep

    # ------------------------------------------------------------------ request
    @staticmethod
    def validate_questions(questions):
        if not isinstance(questions, dict) or not questions:
            raise ValueError('questions must be a non-empty object')
        if len(questions) > MAX_QUESTIONS:
            raise ValueError('at most %d questions are allowed' % MAX_QUESTIONS)
        for qid, question in questions.items():
            if not isinstance(qid, str) or not (1 <= len(qid) <= MAX_QUESTION_ID):
                raise ValueError('question id %r must be a 1..%d character string' % (qid, MAX_QUESTION_ID))
            if not isinstance(question, dict):
                raise ValueError('question %r must be an object' % qid)
            qtype = question.get('type')
            if qtype not in QUESTION_TYPES:
                raise ValueError('question %r: type must be one of %s' % (qid, ', '.join(QUESTION_TYPES)))
            instructions = question.get('instructions')
            if not isinstance(instructions, str) or not instructions.strip():
                raise ValueError('question %r: instructions must be a non-empty string' % qid)
            criteria = question.get('criteria')
            if qtype == 'choice':
                if not isinstance(criteria, dict) or not (2 <= len(criteria) <= MAX_OPTIONS):
                    raise ValueError('question %r: choice criteria must be an object with 2..%d options'
                                     % (qid, MAX_OPTIONS))
                for key, value in criteria.items():
                    if not isinstance(key, str) or not key:
                        raise ValueError('question %r: choice option names must be non-empty strings' % qid)
                    if value not in ('', None) and not isinstance(value, str):
                        raise ValueError('question %r: choice option values must be strings' % qid)
            elif qtype == 'score':
                if not isinstance(criteria, list) or not (2 <= len(criteria) <= MAX_OPTIONS):
                    raise ValueError('question %r: score criteria must be a list with 2..%d levels'
                                     % (qid, MAX_OPTIONS))
                if any(not isinstance(level, str) or not level for level in criteria):
                    raise ValueError('question %r: score levels must be non-empty strings' % qid)
            else:
                if criteria is not None:
                    raise ValueError('question %r: noul takes no criteria' % qid)

    def build_body(self, text, questions, images=None):
        self.validate_questions(questions)
        blocks = []
        if text:
            blocks.append({'type': 'text', 'text': str(text)})
        for image in images or []:
            if not isinstance(image, dict) or not image.get('data'):
                raise ValueError('images need {"data": "<base64>", "mime_type": "image/jpeg"}')
            entry = {'type': 'image', 'data': image['data'],
                     'mime_type': image.get('mime_type') or 'image/jpeg'}
            if image.get('resolution'):
                entry['resolution'] = image['resolution']
            blocks.append(entry)
        if not blocks:
            raise ValueError('at least one text or image block is required')
        payload = {'model': self.model, 'input': blocks[0] if len(blocks) == 1 else blocks,
                   'questions': questions}
        return payload

    def ask(self, text, questions, images=None):
        """POST one decision request. Returns the ``answers`` mapping."""
        body = self.build_body(text, questions, images=images)
        raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
                   'User-Agent': USER_AGENT}
        if self.api_key:
            headers['x-goog-api-key'] = self.api_key
        last_error = None
        for attempt in range(self.retries + 1):
            request = urllib.request.Request(self.url, data=raw, headers=headers, method='POST')
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.loads(response.read().decode('utf-8'))
                answers = payload.get('answers')
                if not isinstance(answers, dict):
                    raise DecisionError('response has no answers object', body=payload)
                return answers
            except urllib.error.HTTPError as exc:
                status = exc.code
                detail = ''
                try:
                    detail = exc.read().decode('utf-8', 'replace')[:400]
                except Exception:
                    pass
                code = None
                message = detail or exc.reason
                try:
                    parsed = json.loads(detail)
                    err = parsed.get('error') or {}
                    code = err.get('code')
                    message = err.get('message') or message
                except Exception:
                    pass
                last_error = DecisionError('decision API returned HTTP %s: %s' % (status, message),
                                           status=status, code=code, body=detail)
                if status in RETRY_STATUSES and attempt < self.retries:
                    self.sleep(self.backoff * (2 ** attempt))
                    continue
                raise last_error
            except urllib.error.URLError as exc:
                last_error = DecisionError('cannot reach %s: %s' % (self.url, exc.reason))
                if attempt < self.retries:
                    self.sleep(self.backoff * (2 ** attempt))
                    continue
                raise last_error
        raise last_error or DecisionError('decision request failed')


# ---------------------------------------------------------------------- summaries
def summarize(answers):
    """Flatten the API answers into ``{qid: {type, conclusion, confidence, ...}}``."""
    out = {}
    for qid, answer in (answers or {}).items():
        if not isinstance(answer, dict):
            continue
        qtype = answer.get('type')
        entry = {'type': qtype, 'confidence': answer.get('confidence')}
        if qtype == 'choice':
            entry['conclusion'] = answer.get('choice')
            entry['probabilities'] = answer.get('probabilities') or {}
        elif qtype == 'score':
            entry['conclusion'] = answer.get('score')
            entry['probabilities'] = answer.get('probabilities') or {}
            entry['legend'] = answer.get('legend') or {}
        elif qtype == 'noul':
            entry['conclusion'] = bool((answer.get('noul') or 0) >= 0.5)
            entry['noul'] = answer.get('noul')
        else:
            entry['conclusion'] = answer.get('choice', answer.get('score', answer.get('noul')))
        out[qid] = entry
    return out


# ---------------------------------------------------------------------- context
def _fmt_score(value):
    if value is None:
        return '未知'
    try:
        return '%.0f' % float(value)
    except (TypeError, ValueError):
        return str(value)


def render_context(state, persona=None, memory=None, extra=None, persona_chars=700):
    """Plain-text brief for the decision model: traits, needs, relationships, memory."""
    state = state or {}
    sim = state.get('sim') or {}
    lines = []
    name = sim.get('name') or 'Sim %s' % sim.get('sim_id')
    age = state.get('age')
    gender = state.get('gender')
    head = '小人「%s」' % name
    if age or gender:
        head += '（%s，%s）' % (age or '?', gender or '?')
    lines.append(head)
    traits = meaningful_traits(state.get('traits') or [])
    lines.append('性格特征：%s' % ('、'.join(traits) if traits else '（未知）'))
    species = state.get('species')
    occult = state.get('occult')
    if occult or (species and str(species).upper() != 'HUMAN'):
        lines.append('种族：%s%s' % (species or 'HUMAN', '（超自然：%s）' % occult if occult else ''))
    prefs = state.get('preferences') or {}
    pref_bits = []
    orientation = prefs.get('orientation')
    if orientation:
        pref_bits.append('取向 %s' % ORIENTATION_LABELS.get(str(orientation).upper(), orientation))
    attracted = prefs.get('attracted_to') or {}
    attract_bits = []
    for key, label in (('male', '男'), ('female', '女')):
        if attracted.get(key) is True:
            attract_bits.append('受%s性吸引' % label)
        elif attracted.get(key) is False:
            attract_bits.append('不受%s性吸引' % label)
    if attract_bits:
        pref_bits.append('、'.join(attract_bits))
    if prefs.get('exploring_sexuality'):
        pref_bits.append('正在探索性取向')
    turn_ons = (prefs.get('attraction') or {}).get('turn_ons') or {}
    turn_offs = (prefs.get('attraction') or {}).get('turn_offs') or {}
    if turn_ons:
        pref_bits.append('吸引点：%s' % '，'.join(
            '%s=%s' % (k, '/'.join(v)) for k, v in turn_ons.items()))
    if turn_offs:
        pref_bits.append('减分点：%s' % '，'.join(
            '%s=%s' % (k, '/'.join(v)) for k, v in turn_offs.items()))
    ww_traits = prefs.get('wickedwhims_traits') or []
    if ww_traits:
        pref_bits.append('WickedWhims 特征：%s' % '、'.join(str(t) for t in ww_traits[:10]))
    if pref_bits:
        lines.append('偏好：' + '；'.join(pref_bits))
    aspiration = state.get('aspiration') or {}
    if aspiration.get('primary'):
        lines.append('人生志向：%s' % aspiration.get('primary'))
    skills = state.get('skills') or []
    if skills:
        lines.append('技能：%s' % '、'.join(
            '%s %s' % (s.get('name'), s.get('level')) for s in skills[:8] if s.get('name')))
    outfit = state.get('outfit') or {}
    if outfit.get('category'):
        parts = []
        for part in outfit.get('parts') or []:
            label = part.get('name') or part.get('body_type')
            if label and label not in parts:
                parts.append(str(label))
        lines.append('当前服饰：%s%s' % (outfit.get('category'),
                                     '（%s）' % '、'.join(parts[:8]) if parts else ''))
    appearance = state.get('appearance') or {}
    look = []
    height = appearance.get('height') or {}
    if height.get('value') is not None:
        look.append('身高 %s' % height.get('value'))
    physique = appearance.get('physique') or {}
    if physique:
        look.append('体型 ' + '、'.join(
            '%s=%s' % (PHYSIQUE_LABELS.get(str(k).upper(), k), v) for k, v in physique.items()))
    if appearance.get('skin_tone') is not None:
        look.append('肤色 %s' % appearance.get('skin_tone'))
    slider_bits = []
    for label, field in (('身体滑条', 'body_modifiers'), ('面部滑条', 'face_modifiers')):
        values = appearance.get(field) or {}
        if values:
            slider_bits.append('%s %d 项' % (label, len(values)))
    if slider_bits:
        look.append('、'.join(slider_bits))
    if look:
        lines.append('外貌：' + '，'.join(look))
    if persona:
        text = str(persona).strip()
        if len(text) > persona_chars:
            text = text[:persona_chars].rstrip() + '…'
        lines.append('人设：' + text.replace('\n', ' '))
    needs = []
    for need in state.get('needs') or []:
        key = str(need.get('name') or '').lower()
        if need.get('percent') is None or key not in NEED_LABELS:
            continue
        needs.append('%s %s' % (NEED_LABELS[key], _fmt_score(need.get('percent'))))
    if needs:
        lines.append('当前需求（0 最差，100 满）：' + '，'.join(needs))
    mood = state.get('mood') or {}
    if mood.get('name'):
        lines.append('情绪：%s（强度 %s）' % (mood.get('name'), mood.get('intensity')))
    buffs = []
    for buff in state.get('buffs') or []:
        bname = str(buff.get('name') or '')
        if not bname or 'hidden' in bname.lower() or bname.lower().startswith('trait_'):
            continue
        if bname not in buffs:
            buffs.append(bname)
    if buffs:
        lines.append('身上的心情效果：' + '、'.join(buffs[:8]))
    queue = state.get('interaction_queue') or []
    if queue:
        running = [q.get('name') for q in queue if q.get('is_running')]
        lines.append('动作队列：%s' % ('、'.join(running) if running else '空闲'))
    else:
        lines.append('动作队列：空闲')
    funds = (state.get('funds') or {}).get('money')
    if funds is not None:
        lines.append('家庭资金：%s' % funds)
    relationships = state.get('relationships') or []
    if relationships:
        rows = []
        for rel in relationships[:8]:
            bits = []
            if rel.get('friendship') is not None:
                bits.append('友谊 %s' % _fmt_score(rel.get('friendship')))
            if rel.get('romance') is not None:
                bits.append('浪漫 %s' % _fmt_score(rel.get('romance')))
            labels = rel.get('labels') or {}
            tags = []
            for item in labels.get('family') or []:
                tags.append(FAMILY_LABELS.get(item, item))
            if labels.get('friendship'):
                tags.append(FRIENDSHIP_LABELS.get(labels['friendship'], labels['friendship']))
            for item in labels.get('romance') or []:
                tags.append(ROMANCE_LABELS.get(item, item))
            for item in labels.get('milestones') or []:
                tags.append(MILESTONE_LABELS.get(item, item))
            if labels.get('attraction'):
                tags.append('吸引力' + ATTRACTION_LABELS.get(labels['attraction'], labels['attraction']))
            if tags:
                bits.append('、'.join(tags))
            tag = '（同住）' if rel.get('is_household') else ''
            species = rel.get('species')
            if species and species != 'HUMAN':
                tag += '（%s）' % species
            rows.append('%s%s：%s' % (rel.get('name') or rel.get('sim_id'), tag, '，'.join(bits) or '无往来'))
        lines.append('重要人际关系：' + '；'.join(rows))
    family = state.get('family') or {}
    if family:
        parts = []
        for group, label in (('parents', '父母'), ('grandparents', '祖辈'), ('siblings', '兄弟姐妹'),
                             ('children', '子女'), ('other', '其他亲属')):
            entries = family.get(group) or []
            if not entries:
                continue
            names = []
            for item in entries[:8]:
                name = item.get('name') or ('Sim %s' % item.get('sim_id'))
                token = FAMILY_LABELS.get(item.get('relation'), item.get('relation'))
                if token and token != label:
                    name = '%s（%s）' % (name, token)
                names.append(name)
            parts.append('%s：%s' % (label, '、'.join(names)))
        if parts:
            lines.append('亲属：' + '；'.join(parts))
    nearby = state.get('nearby_sims') or []
    if nearby:
        rows = []
        for other in nearby[:6]:
            bits = [other.get('name') or str(other.get('sim_id'))]
            if other.get('distance') is not None:
                bits.append('%.1f 米' % float(other['distance']))
            if other.get('friendship') is not None:
                bits.append('友谊 %s' % _fmt_score(other.get('friendship')))
            if other.get('romance') is not None and other.get('romance'):
                bits.append('浪漫 %s' % _fmt_score(other.get('romance')))
            rows.append('，'.join(bits))
        lines.append('附近的人：' + '；'.join(rows))
    objects = [o.get('name') for o in state.get('nearby_objects') or [] if o.get('name')]
    if objects:
        unique = []
        for item in objects:
            if item not in unique:
                unique.append(item)
        lines.append('附近可交互物件：' + '、'.join(unique[:12]))
    if memory:
        if isinstance(memory, dict):
            long_term = [str(item) for item in (memory.get('long_term') or []) if item]
            recent = [str(item) for item in (memory.get('recent') or []) if item]
        else:
            long_term, recent = [], [str(item) for item in memory if item]
        if long_term:
            lines.append('长期记忆（性格、重要的人、习惯、往日总结）：')
            for item in long_term:
                lines.append('- ' + item)
        if recent:
            lines.append('最近的经历：')
            for item in recent:
                lines.append('- ' + item)
    if extra:
        lines.append(str(extra))
    return '\n'.join(lines)


def build_action_questions(candidates, allow_idle=True, urgency=True):
    options = []
    for action in candidates:
        if action not in options:
            options.append(action)
    if allow_idle and 'idle' not in options:
        options.append('idle')
    if len(options) < 2:
        raise ValueError('need at least two candidate actions to ask the model')
    questions = {
        'next_action': {
            'type': 'choice',
            'instructions': '根据这个小人此刻的性格特征、需求、人际关系和记忆，他接下来最应该做的一件事是什么？'
                            '选项 idle 表示现在什么都不用做。',
            'criteria': dict((option, '') for option in options),
        },
    }
    if urgency:
        questions['urgency'] = {
            'type': 'score',
            'instructions': '这个小人现在需要被立刻照顾的紧急程度有多高？',
            'criteria': ['低', '中', '高'],
        }
    questions['should_act'] = {
        'type': 'noul',
        'instructions': '现在是否应该立刻把选中的动作排进他的动作队列？',
    }
    return questions


def _highest_probability(probabilities, options):
    """Return the option with the largest probability, or None when unavailable."""
    best = None
    best_score = None
    for option in options:
        try:
            score = float((probabilities or {}).get(option))
        except (TypeError, ValueError):
            continue
        if best_score is None or score > best_score:
            best, best_score = option, score
    return best


def decide_next_action(client, state, candidates, persona=None, memory=None,
                       allow_idle=True, min_confidence=0.4, extra=None):
    """Ask the model to pick one of *candidates*. Returns a dict with the choice and confidence.

    Low confidence never drops the decision: when ``confidence < min_confidence``
    the candidate with the highest probability wins (``low_confidence`` is set
    so the caller can log it).  ``idle`` is only honoured when the model is
    actually confident about it, so a hesitant model cannot stall a sim forever.
    """
    text = render_context(state, persona=persona, memory=memory, extra=extra)
    text += '\n\n可选动作：' + '、'.join(candidates) + ('、idle' if allow_idle else '')
    questions = build_action_questions(candidates, allow_idle=allow_idle)
    answers = client.ask(text, questions)
    summary = summarize(answers)
    chosen = summary.get('next_action') or {}
    action = chosen.get('conclusion')
    probabilities = chosen.get('probabilities') or {}
    confidence = chosen.get('confidence')
    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        confidence = 0.0
    valid = action in candidates or (action == 'idle' and allow_idle)
    confident = confidence >= float(min_confidence)
    top_action = _highest_probability(probabilities, candidates)
    low_confidence = False
    if confident and valid:
        picked = action
    else:
        low_confidence = True
        if top_action is not None:
            picked = top_action
        elif action in candidates:
            picked = action
        else:
            picked = None
    return {
        'action': picked,
        'raw_action': action,
        'confidence': confidence,
        'confident': confident,
        'low_confidence': low_confidence,
        'top_action': top_action,
        'probabilities': probabilities,
        'urgency': (summary.get('urgency') or {}).get('conclusion'),
        'should_act': (summary.get('should_act') or {}).get('conclusion'),
        'usable': bool(confident and valid),
        'summary': summary,
        'brief': text,
    }


# ---------------------------------------------------------------------- CLI
def _load_events(path, limit):
    if not path or not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                out.append(record)
    except OSError:
        return []
    lines = []
    for record in out[-limit:]:
        if not isinstance(record, dict):
            continue
        if record.get('type') == 'action':
            lines.append('让%s做了 %s（%s）' % (record.get('sim_name') or record.get('sim_id'),
                                             record.get('action'), '成功' if record.get('ok') else '失败'))
        elif record.get('type'):
            lines.append('%s %s' % (record.get('type'), record.get('message') or record.get('sim_name') or ''))
    return lines


def _default_candidates():
    try:
        import s4cli
        tuning_map = s4cli.load_tuning_map()
        return [name for name in (tuning_map.get('actions') or {}).keys()]
    except Exception:
        return ['eat', 'sleep', 'toilet', 'shower', 'computer', 'watch_tv', 'chat', 'nap', 'snack']


def _print_summary(summary, raw_action=None, threshold=None):
    for qid, entry in summary.items():
        qtype = entry.get('type')
        confidence = entry.get('confidence')
        conf_text = ('%.2f' % confidence) if isinstance(confidence, (int, float)) else str(confidence)
        if qtype == 'choice':
            probs = entry.get('probabilities') or {}
            top = sorted(probs.items(), key=lambda kv: -kv[1])[:3]
            detail = ', '.join('%s %.2f' % (k, v) for k, v in top)
            print('%s: choice=%s  confidence=%s  [%s]' % (qid, entry.get('conclusion'), conf_text, detail))
        elif qtype == 'score':
            legend = entry.get('legend') or {}
            score = entry.get('conclusion')
            label = ''
            if isinstance(score, (int, float)) and legend:
                index = int(round(score))
                label = legend.get(str(index), '')
            print('%s: score=%.2f%s  confidence=%s' % (qid, float(score or 0.0),
                                                       (' (%s)' % label) if label else '', conf_text))
        else:
            print('%s: noul=%s  confidence=%s' % (qid, entry.get('conclusion'), conf_text))
    if raw_action is not None and threshold is not None:
        print('-> 模型选择: %s（原始 %s，置信度阈值 %s）' % (raw_action or '不动作', raw_action or '-', threshold))


def build_parser():
    parser = argparse.ArgumentParser(description='Ask the decision API what a sim should do next.')
    parser.add_argument('--url', default=None,
                        help='decision endpoint (env S4_DECISION_URL / GEMINI_DECISION_CUSTOM_URL, or external/.decision_url)')
    parser.add_argument('--api-key', default=None, help='API key (env S4_DECISION_KEY)')
    parser.add_argument('--model', default=None, help='model name (default %s)' % DEFAULT_MODEL)
    parser.add_argument('--timeout', type=float, default=None)
    parser.add_argument('--base-url', default=None, help='bridge URL for --sim (env S4BRIDGE_URL)')
    parser.add_argument('--token', default=None, help='bridge token (env S4BRIDGE_TOKEN)')
    parser.add_argument('--sim', help='sim id or name: read state from the bridge')
    parser.add_argument('--candidates', help='comma separated actions to choose from (default: tuning_map)')
    parser.add_argument('--persona', help='persona markdown file to include')
    parser.add_argument('--memory', default=None, help='jsonl log to use as recent memory (default logs/events.jsonl)')
    parser.add_argument('--memory-lines', type=int, default=8)
    parser.add_argument('--min-confidence', type=float, default=0.4)
    parser.add_argument('--no-idle', action='store_true', help='do not offer "idle" as an option')
    parser.add_argument('--text', help='raw text brief instead of --sim')
    parser.add_argument('--question', help='raw mode: one question')
    parser.add_argument('--choices', help='raw mode: comma separated choice options')
    parser.add_argument('--json', action='store_true', help='print JSON instead of text')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        client = DecisionClient(url=args.url, api_key=args.api_key, model=args.model, timeout=args.timeout)
    except DecisionError as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 2
    if args.text:
        questions = {}
        if args.choices:
            questions['q1'] = {'type': 'choice', 'instructions': args.question or '请选择最合适的一项。',
                               'criteria': dict((c.strip(), '') for c in args.choices.split(',') if c.strip())}
        else:
            questions['q1'] = {'type': 'noul', 'instructions': args.question or '请判断。'}
        try:
            answers = client.ask(args.text, questions)
        except (DecisionError, ValueError) as exc:
            print('error: %s' % exc, file=sys.stderr)
            return 2
        summary = summarize(answers)
        if args.json:
            print(json.dumps({'answers': answers, 'summary': summary}, ensure_ascii=False, indent=2))
        else:
            _print_summary(summary)
        return 0

    if not args.sim:
        print('error: give --sim <id|name> or --text "..."', file=sys.stderr)
        return 2
    import s4cli
    bridge = s4cli.Client(args.base_url, token=args.token)
    try:
        _status, env = bridge.request('GET', '/sim/%s/state' % s4cli.quote(args.sim, safe=''))
    except s4cli.CliError as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 2
    state = env.get('data') or {}
    candidates = ([c.strip() for c in args.candidates.split(',') if c.strip()]
                  if args.candidates else _default_candidates())
    persona = None
    if args.persona:
        try:
            with open(args.persona, 'r', encoding='utf-8') as fh:
                persona = fh.read()
        except OSError as exc:
            print('warning: cannot read persona: %s' % exc, file=sys.stderr)
    memory_path = args.memory or os.path.join(HERE, 'logs', 'events.jsonl')
    memory = _load_events(memory_path, args.memory_lines)
    try:
        result = decide_next_action(client, state, candidates, persona=persona, memory=memory,
                                    allow_idle=not args.no_idle, min_confidence=args.min_confidence)
    except (DecisionError, ValueError) as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_summary(result['summary'], raw_action=result['raw_action'],
                       threshold=args.min_confidence)
        if result.get('low_confidence'):
            print('-> 置信度不足，采用概率最高的一项: %s' % (result['action'] or '不动作'))
        print('-> 采用: %s' % (result['action'] or '不动作'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
