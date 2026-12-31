"""Adapters between the bridge and the game world.

``LiveGameAdapter`` is the only module that touches Sims 4 APIs. It is written
defensively on purpose: a renamed attribute on some game build must degrade to
``None`` / ``[]`` instead of raising inside the game's main loop.

All methods here are called from the main-thread pump (see dispatch.py), never
from an HTTP worker thread.

API notes (cross-checked against the reference projects in ``reference/``):
* needs/motives live on ``sim_info.commodity_tracker`` (raw range -100..100),
  not on a ``needs_manager``; the old path is kept only as a fallback.
* buffs: ``sim_info.Buffs``; mood: ``sim_info.get_mood()`` / ``get_mood_intensity()``.
* interaction queue: ``sim.queue`` (iterable, running first) + ``sim.si_state``.
* pushing an interaction: resolve the affordance via the INTERACTION instance
  manager, build a real ``InteractionContext`` and call
  ``sim.push_super_affordance(aff, target, ctx)``; fall back to
  ``AffordanceObjectPair(...).test_and_execute(ctx)`` and to mixer enumeration.
* cancelling: ``interaction.cancel(FinishingType.USER_CANCEL, reason)``.
* cheats: ``sims4.commands.execute(command, connection_id)``; console output is
  captured by wrapping ``sims4.commands.output`` / ``cheat_output``.
"""

import math
import time

from .dispatch import BridgeError
from .protocol import ErrorCode
from .util import (as_float, flag, get_logger, safe_call, safe_get, to_jsonable,
                   vec3)

log = get_logger()

_NEED_PREFIXES = ('commodity_motive_', 'commodity_', 'statistic_need_', 'motive_', 'statistic_', 'need_')
_OBJECT_PREFIXES = ('object_',)
_PRIORITY_NAMES = ('low', 'high', 'critical')
_INSERT_NAMES = ('next', 'first', 'last')

# Traits that are plumbing (gender/age/occult/orientation/relationship
# expectations/reputation/WickedWhims internals) rather than personality.
_NOISE_TRAIT_PREFIXES = ('GenderOptions_', 'Occult', 'Hidden_', 'RelExpectations_',
                         'Reputation_', 'SexualOrientation_', 'Handedness_', 'TURBODRIVER:',
                         'WickedWhims', 'Gender', 'Pregnancy', 'EssenceOf', 'WalkStyle',
                         'CivicPolicy_', 'isCustomGender', 'Fear_', 'Species_', 'Lifestyle',
                         'roBurky_')
_NOISE_TRAIT_NAMES = ('youngAdult', 'teen', 'adult', 'elder', 'child', 'toddler', 'infant', 'baby')


def _is_noise_trait(name):
    """True for plumbing traits: hidden/gender/occult/mod internals, not personality."""
    if not name or name in _NOISE_TRAIT_NAMES:
        return True
    for prefix in _NOISE_TRAIT_PREFIXES:
        if name.startswith(prefix):
            return True
    # Personality traits are CamelCase single words (Creative, Lazy, ...); plumbing
    # names carry an underscore or start lower-case (isCustomGender, Fear_..., mod_trait).
    if '_' in name or name[:1].islower():
        return True
    return False


def _round_score(value):
    if value is None:
        return None
    try:
        return round(float(value), 1)
    except Exception:
        return None


def _strip_prefix(raw, prefixes):
    name = str(raw)
    low = name.lower()
    for prefix in prefixes:
        if low.startswith(prefix):
            return name[len(prefix):]
    return name


# TS4 sims.sim_info_types.Age is an IntFlag: BABY=1, TODDLER=2, CHILD=4,
# TEEN=8, YOUNGADULT=16, ADULT=32, ELDER=64 (INFANT was appended later).
_AGE_FLAGS = ((1, 'BABY'), (2, 'TODDLER'), (4, 'CHILD'), (8, 'TEEN'),
              (16, 'YOUNGADULT'), (32, 'ADULT'), (64, 'ELDER'), (128, 'INFANT'))
# sims.sim_info_types.Gender is an IntFlag too: 0x1000 MALE, 0x2000 FEMALE.
_GENDER_MALE_FLAG = 0x1000
_GENDER_FEMALE_FLAG = 0x2000
# sims.occult.occult_enums.OccultType is an IntFlag: HUMAN=1, ALIEN=2, VAMPIRE=4,
# MERMAID=8, WITCH=16, WEREWOLF=32, FAIRY=64.  sim_info.current_occult_types
# holds the active one; the traits are the fallback when the property is absent.
_OCCULT_FLAGS = ((2, 'ALIEN'), (4, 'VAMPIRE'), (8, 'MERMAID'), (16, 'WITCH'),
                 (32, 'WEREWOLF'), (64, 'FAIRY'))
_OCCULT_TRAIT_TYPES = {
    'werewolf': 'WEREWOLF', 'vampire': 'VAMPIRE', 'witch': 'WITCH',
    'mermaid': 'MERMAID', 'alien': 'ALIEN', 'fairy': 'FAIRY',
    'fairysim': 'FAIRY', 'plantsim': 'PLANTSIM', 'robot': 'ROBOT',
    'ghost': 'GHOST', 'skeleton': 'SKELETON', 'mummy': 'MUMMY',
}
# sim_info.physique is a comma separated float string indexed by
# sims.sim_info.SimInfo.BodyBlendTypes (HEAVY=0 ... WAIST_NARROW=8).
_BODY_BLEND_TYPES = ('HEAVY', 'FIT', 'LEAN', 'BONY', 'PREGNANT', 'HIPS_WIDE',
                     'HIPS_NARROW', 'WAIST_WIDE', 'WAIST_NARROW')
# Skill tuning names carry an age/rank prefix (AdultMajor_HomestyleCooking).
# Lower-case on purpose: _strip_prefix() matches against the lower-cased name.
_SKILL_PREFIXES = ('adultmajor_', 'adultminor_', 'childmajor_', 'childminor_',
                   'teenmajor_', 'teenminor_', 'toddlermajor_', 'toddlerminor_',
                   'hidden_')
# sims.outfits.outfit_enums.OutfitCategory (get_current_outfit() returns the
# raw int from the sim proto, so the enum import is only a fallback).
_OUTFIT_CATEGORY_NAMES = {
    -1: 'CURRENT_OUTFIT', 0: 'EVERYDAY', 1: 'FORMAL', 2: 'ATHLETIC', 3: 'SLEEP',
    4: 'PARTY', 5: 'BATHING', 6: 'CAREER', 7: 'SITUATION', 8: 'SPECIAL',
    9: 'SWIMWEAR', 10: 'HOTWEATHER', 11: 'COLDWEATHER', 12: 'BATUU',
    13: 'SMALL_BUSINESS',
}


def _enum_label(value, module_name=None, class_name=None):
    """Readable member name for enum-like values.

    The game's enums (Age, Gender, Species, OutfitCategory...) subclass int, so
    ``to_jsonable`` would serialise them as raw numbers (16, 4096). Prefer the
    enum's own ``.name`` and fall back to rebuilding it from its integer value.
    """
    if value is None:
        return None
    name = getattr(value, 'name', None)
    if isinstance(name, str) and name:
        return name.upper()
    if module_name and class_name:
        try:
            module = __import__(module_name, fromlist=[class_name])
            enum_cls = getattr(module, class_name)
            try:
                return enum_cls(int(value)).name.upper()
            except Exception:
                pass
        except Exception:
            pass
    if isinstance(value, str):
        text = value.strip()
        return text.upper() if text else None
    return None


def _gender_label(value):
    """'MALE' / 'FEMALE' from a Gender flag (0x1000 male, 0x2000 female) or enum."""
    if value is None:
        return None
    name = getattr(value, 'name', None)
    if isinstance(name, str) and name:
        upper = name.upper()
        if 'FEMALE' in upper:
            return 'FEMALE'
        if 'MALE' in upper:
            return 'MALE'
    try:
        number = int(value)
    except Exception:
        number = None
    if number is not None:
        male = bool(number & _GENDER_MALE_FLAG)
        female = bool(number & _GENDER_FEMALE_FLAG)
        if male and not female:
            return 'MALE'
        if female and not male:
            return 'FEMALE'
        if number == 1:
            return 'MALE'
        if number == 2:
            return 'FEMALE'
    return _enum_label(value, 'sims.sim_info_types', 'Gender')


def _age_label(value):
    """'BABY' / 'TODDLER' / 'CHILD' / 'TEEN' / 'YOUNGADULT' / 'ADULT' / 'ELDER'."""
    if value is None:
        return None
    name = getattr(value, 'name', None)
    if isinstance(name, str) and name:
        return name.upper()
    label = _enum_label(value, 'sims.sim_info_types', 'Age')
    if label:
        return label
    try:
        number = int(value)
    except Exception:
        return None
    for bit, label in _AGE_FLAGS:
        if number == bit:
            return label
    return str(number)


def _species_label(value):
    if value is None:
        return None
    name = getattr(value, 'name', None)
    if isinstance(name, str) and name:
        return name.upper()
    label = _enum_label(value, 'sims.sim_info_types', 'Species')
    if label:
        return label
    try:
        number = int(value)
    except Exception:
        return None
    if number == 0:
        return 'HUMAN'
    return str(number)


def _tuning_name(obj):
    """Tuning/class name of a game object (``None`` stays ``None``)."""
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj
    name = safe_get(obj, '__name__')
    if isinstance(name, str) and name:
        return name
    name = safe_get(obj, 'name')
    if isinstance(name, str) and name:
        return name
    try:
        return type(obj).__name__
    except Exception:
        return None


def _compact(text):
    return ''.join(ch for ch in str(text).lower() if ch.isalnum())


def _snake(text):
    """CamelCase / kebab / spaced identifier -> lower snake_case."""
    out = []
    prev_word = False
    for ch in str(text or ''):
        if ch in '- .':
            if out and out[-1] != '_':
                out.append('_')
            prev_word = False
            continue
        if ch.isupper() and prev_word:
            out.append('_')
        out.append(ch.lower())
        prev_word = ch.isalnum()
    return ''.join(out).strip('_')


# Active friendship bit priority (strongest / most specific first).
_FRIENDSHIP_PRIORITY = ('best_friends', 'bff', 'good_friends', 'friends', 'friend',
                        'acquaintances', 'acquaintance', 'neutral', 'disliked',
                        'enemies', 'enemy')
# romantic-* / romantic_* bits -> milestone tokens.
_ROMANTIC_MILESTONES = {
    'married': 'married', 'engaged': 'engaged', 'fiance': 'engaged',
    'have_done_woo_hoo': 'woohoo', 'have_done_woo_hoo_recently': 'woohoo_recently',
    'woohoo': 'woohoo', 'woohoo_recently': 'woohoo_recently',
    'first_kiss': 'first_kiss',
}
# Other named bits (lower-case, alnum only) -> milestone tokens.
_EXTRA_MILESTONES = {
    'havebeenromantic': 'have_been_romantic',
    'hasbeenfriends': 'have_been_friends',
    'bitnolongerfriends': 'no_longer_friends',
    'nolongerfriends': 'no_longer_friends',
    'lifemilestonebitfellinlove': 'fell_in_love',
    'fellinlove': 'fell_in_love',
    # romantic_Target_CheatedWith_Actor is already handled by the romantic_*
    # branch; these cover builds/variants that drop the prefix.
    'targetcheatedwithactor': 'target_cheated_with_actor',
    'relationshipbittargetcheatedwithactor': 'target_cheated_with_actor',
}
# WickedWhims attraction bits (lower-case, alnum only) -> readable level.
_ATTRACTION_LEVELS = {
    'veryhigh': 'very_high', 'high': 'high', 'medium': 'medium',
    'low': 'low', 'verylow': 'very_low', 'none': 'none', 'nothot': 'not_hot',
}
# Fallback relation token when get_family_relationship_bit() gives nothing.
_FAMILY_GROUP_RELATIONS = {
    'parents': 'parent', 'children': 'child', 'siblings': 'sibling',
    'grandparents': 'grandparent', 'other': 'relative',
}


def _relationship_labels(bits):
    """Group raw relationship bit names into readable labels.

    Returns ``{'family': [...], 'friendship': str|None, 'romance': [...],
    'attraction': str|None, 'milestones': [...]}`` with snake_case tokens
    (e.g. ``family: ['brother_sister']``, ``romance: ['romantic_interest']``,
    ``attraction: 'low'``, ``milestones: ['no_longer_friends', 'woohoo']``).
    """
    family = []
    friendship = []
    romance = []
    milestones = []
    attraction = None
    for raw in bits or ():
        name = str(raw or '').strip()
        if not name:
            continue
        low = name.lower()
        if low.startswith('family_'):
            tail = name[len('family_'):]
            if tail.startswith('Target_Is') and tail.endswith('Of_Actor'):
                rel = _snake(tail[len('Target_Is'):-len('Of_Actor')])
                if rel and rel not in family:
                    family.append(rel)
            continue
        if low.startswith('friendship-') or low.startswith('friendship_'):
            token = _snake(name[11:])
            if token and token not in friendship:
                friendship.append(token)
            continue
        if low.startswith('romanticcombo_'):
            token = _snake(name[len('romanticcombo_'):])
            if token and token not in romance:
                romance.append(token)
            continue
        if low.startswith('romantic-') or low.startswith('romantic_'):
            token = _snake(name[9:])
            token = _ROMANTIC_MILESTONES.get(token, token)
            if token and token not in milestones:
                milestones.append(token)
            continue
        compact = low.replace('_', '').replace('-', '')
        if compact in _EXTRA_MILESTONES:
            token = _EXTRA_MILESTONES[compact]
            if token not in milestones:
                milestones.append(token)
            continue
        if 'attractiveness_visual_' in low:
            tail = low.rsplit('attractiveness_visual_', 1)[1]
            token = _ATTRACTION_LEVELS.get(_compact(tail), _snake(tail))
            if token:
                attraction = token
            continue
        if 'attractiveness_noticed_' in low:
            if attraction is None:
                tail = low.rsplit('attractiveness_noticed_', 1)[1]
                attraction = 'noticed_' + _ATTRACTION_LEVELS.get(_compact(tail), _snake(tail))
            continue
    status = None
    for token in _FRIENDSHIP_PRIORITY:
        if token in friendship:
            status = token
            break
    if status is None and friendship:
        status = friendship[0]
    return {'family': family, 'friendship': status, 'romance': romance,
            'attraction': attraction, 'milestones': milestones}


def _parse_gender_interest(tail):
    """'male' / 'notmale' / 'female' / 'notfemale' (plural 's' tolerated)."""
    tail = str(tail).lstrip('s')
    if tail.startswith('not'):
        return tail[3:], False
    return tail, True


def _distance(a, b):
    if a is None or b is None:
        return None
    try:
        dx = a[0] - b[0]
        dy = a[1] - b[1]
        dz = a[2] - b[2]
        return round(math.sqrt(dx * dx + dy * dy + dz * dz), 3)
    except Exception:
        return None


class LiveGameAdapter(object):
    """Talks to the running game. Every method is main-thread only."""

    name = 'live'

    # ------------------------------------------------------------------ low level
    def _services(self):
        import services
        return services

    def _zone(self):
        try:
            return self._services().current_zone()
        except Exception:
            return None

    def _sim_info_manager(self):
        try:
            return self._services().sim_info_manager()
        except Exception:
            return None

    def _active_household(self):
        try:
            return self._services().active_household()
        except Exception:
            return None

    def _first_client(self):
        try:
            return self._services().client_manager().get_first_client()
        except Exception:
            return None

    def _connection_id(self):
        client = self._first_client()
        try:
            return int(getattr(client, 'id', 0) or 0)
        except Exception:
            return 0

    def _zone_info(self):
        """Return ``(ready, zone_id, lot_id, zone)``. Never raises.

        The game considers a lot playable when the zone state is RUNNING (live or
        build mode). ``is_zone_loaded`` alone can be true while a modal screen
        still holds the game, so the state name is preferred when available.
        """
        zone = self._zone()
        if zone is None:
            return False, None, None, None
        state = safe_get(zone, '_zone_state')
        state_name = safe_get(state, 'name')
        if state_name is not None:
            loaded = str(state_name) == 'RUNNING'
        else:
            loaded_flag = safe_get(zone, 'is_zone_loaded')
            loaded = True if loaded_flag is None else bool(loaded_flag)
        manager = self._sim_info_manager()
        ready = bool(loaded and manager is not None)
        return ready, safe_get(zone, 'id'), safe_get(zone, 'lot_id'), zone

    def _iter_sims(self, manager):
        if manager is None:
            return []
        try:
            return list(manager.values())
        except Exception:
            try:
                return list(manager)
            except Exception:
                return []

    def _in_zone(self, sim_info, zone_id):
        sim_zone_id = safe_get(sim_info, 'zone_id')
        if zone_id is None or sim_zone_id is None:
            return True
        return sim_zone_id == zone_id

    def _sim_instance(self, sim_info):
        sim = safe_call(sim_info, 'get_sim_instance')
        if sim is None:
            sim = safe_get(sim_info, 'sim_instance')
        return sim

    # ------------------------------------------------------------------ health
    def health(self):
        ready, zone_id, lot_id, _zone = self._zone_info()
        sim_count = 0
        if ready:
            try:
                sim_count = len(self.list_sims())
            except Exception:
                sim_count = 0
        return {
            'ready': bool(ready),
            'zone_id': to_jsonable(zone_id),
            'lot_id': to_jsonable(lot_id),
            'sim_count': sim_count,
        }

    # ------------------------------------------------------------------ reads
    def list_sims(self):
        ready, zone_id, _lot_id, _zone = self._zone_info()
        if not ready:
            raise BridgeError(ErrorCode.GAME_NOT_READY,
                              'the game is not in a running zone (main menu, loading screen or a modal window)', 503)
        manager = self._sim_info_manager()
        active_household = self._active_household()
        result = []
        for sim_info in self._iter_sims(manager):
            if not self._in_zone(sim_info, zone_id):
                continue
            try:
                result.append(self._sim_summary(sim_info, active_household))
            except Exception:
                log.exception('failed to summarise a sim, skipping it')
        result.sort(key=lambda item: (not item.get('is_household'), str(item.get('name') or '')))
        return result

    def _sim_name(self, sim_info):
        full = safe_get(sim_info, 'full_name')
        if isinstance(full, str) and full.strip():
            return full.strip()
        first = safe_get(sim_info, 'first_name') or ''
        last = safe_get(sim_info, 'last_name') or ''
        name = ('%s %s' % (first, last)).strip()
        if not name:
            sim_id = safe_get(sim_info, 'sim_id', 'id')
            name = 'Sim %s' % sim_id
        return name

    def _sim_summary(self, sim_info, active_household=None):
        sim_id = safe_get(sim_info, 'sim_id', 'id')
        first = safe_get(sim_info, 'first_name') or ''
        last = safe_get(sim_info, 'last_name') or ''
        name = self._sim_name(sim_info)
        household = safe_get(sim_info, 'household')
        household_id = safe_get(sim_info, 'household_id') or safe_get(household, 'id')
        active_id = safe_get(active_household, 'id')
        is_household = bool(active_household is not None and household is active_household)
        if not is_household and household_id is not None and active_id is not None:
            is_household = household_id == active_id
        sim = self._sim_instance(sim_info)
        position = vec3(safe_get(sim, 'position')) if sim is not None else None
        if position is None:
            position = vec3(safe_get(sim_info, 'position'))
        level = safe_get(sim, 'level') if sim is not None else None
        if level is None:
            level = safe_get(sim_info, 'level')
        queue_items = self._queue_items(sim_info)
        current = None
        for item in queue_items:
            if item.get('is_running'):
                current = item.get('name')
                break
        return {
            'sim_id': str(sim_id) if sim_id is not None else None,
            'name': name,
            'first_name': str(first),
            'last_name': str(last),
            'gender': _gender_label(safe_get(sim_info, 'gender')),
            'age': _age_label(safe_get(sim_info, 'age')),
            'species': _species_label(safe_get(sim_info, 'species')),
            'occult': self._occult(sim_info),
            'household_name': to_jsonable(safe_get(household, 'name')),
            'is_household': is_household,
            'is_selectable': flag(sim_info, 'is_selectable'),
            'household_id': str(household_id) if household_id is not None else None,
            'position': position,
            'level': to_jsonable(level),
            'current_interaction': current,
        }

    def _find_sim(self, sim_id):
        ready, zone_id, _lot_id, _zone = self._zone_info()
        if not ready:
            raise BridgeError(ErrorCode.GAME_NOT_READY,
                              'the game is not in a running zone (main menu, loading screen or a modal window)', 503)
        key = str(sim_id).strip()
        if not key:
            raise BridgeError(ErrorCode.BAD_REQUEST, 'sim id is empty', 400)
        name_match = None
        for sim_info in self._iter_sims(self._sim_info_manager()):
            if not self._in_zone(sim_info, zone_id):
                continue
            sid = safe_get(sim_info, 'sim_id', 'id')
            if sid is not None and str(sid) == key:
                return sim_info
            full = self._sim_name(sim_info)
            if full and full.lower() == key.lower():
                name_match = sim_info
        return name_match

    def get_sim_state(self, sim_id):
        sim_info = self._find_sim(sim_id)
        if sim_info is None:
            raise BridgeError(ErrorCode.SIM_NOT_FOUND,
                              'no sim with id or name %r in the current zone' % (sim_id,), 404)
        _ready, zone_id, _lot_id, _zone = self._zone_info()
        sim = self._sim_instance(sim_info)
        summary = self._sim_summary(sim_info, self._active_household())
        return {
            'sim': summary,
            'needs': self._needs(sim_info),
            'buffs': self._buffs(sim_info),
            'mood': self._mood(sim_info),
            'funds': self._funds(sim_info),
            'interaction_queue': self._queue_items(sim_info),
            'career': self._careers(sim_info),
            'traits': self._traits(sim_info),
            'traits_raw': self._raw_trait_names(sim_info),
            'relationships': self._relationships(sim_info),
            'family': self._family(sim_info),
            'nearby_objects': self._nearby_objects(sim_info, limit=30),
            'nearby_sims': self._nearby_sims(sim_info, radius=15.0),
            'age': summary.get('age'),
            'gender': summary.get('gender'),
            'species': summary.get('species'),
            'occult': summary.get('occult'),
            'aspiration': self._aspiration(sim_info),
            'skills': self._skills(sim_info),
            'preferences': self._preferences(sim_info, summary.get('gender')),
            'outfit': self._outfit(sim_info),
            'appearance': self._appearance(sim_info, sim),
            'pregnancy': self._pregnancy(sim_info),
            'zone_id': to_jsonable(zone_id),
            'timestamp': round(time.time(), 3),
        }

    # ------------------------------------------------------------------ state pieces
    def _needs(self, sim_info):
        """Motives from the commodity tracker (raw -100..100), needs_manager as fallback."""
        out = []
        tracker = safe_get(sim_info, 'commodity_tracker')
        if tracker is not None:
            commodities = safe_call(tracker, 'get_all_commodities')
            if commodities is None:
                try:
                    commodities = list(tracker)
                except Exception:
                    commodities = None
            for commodity in (commodities or []):
                try:
                    stat_type = safe_get(commodity, 'stat_type')
                    raw_name = safe_get(stat_type, '__name__') or type(commodity).__name__
                    if 'motive' not in str(raw_name).lower():
                        continue
                    visible = safe_get(commodity, 'is_visible')
                    if visible is False:
                        continue
                    value = as_float(safe_call(commodity, 'get_value'))
                    minimum = as_float(safe_get(commodity, 'min_value'), -100.0)
                    maximum = as_float(safe_get(commodity, 'max_value'), 100.0)
                    if value is None or maximum is None or maximum == minimum:
                        continue
                    percent = round(max(0.0, min(100.0, (value - minimum) / (maximum - minimum) * 100.0)), 1)
                    out.append({
                        'id': str(raw_name),
                        'name': _strip_prefix(raw_name, _NEED_PREFIXES),
                        'value': round(value, 2),
                        'min': minimum,
                        'max': maximum,
                        'percent': percent,
                    })
                except Exception:
                    continue
        if out:
            return out
        # fallback: needs_manager.all_needs (older/other builds)
        raw = None
        manager = safe_get(sim_info, 'needs_manager')
        if manager is not None:
            raw = safe_get(manager, 'all_needs', '_all_needs')
            if raw is None:
                raw = safe_call(manager, 'get_all_needs')
        if raw is None:
            raw = safe_call(sim_info, 'get_all_needs')
        if raw is None:
            return []
        try:
            values = list(raw.values()) if isinstance(raw, dict) else list(raw)
        except Exception:
            return []
        for need in values:
            try:
                stat_type = safe_get(need, 'stat_type')
                raw_name = safe_get(stat_type, '__name__') or type(need).__name__
                value = as_float(safe_call(need, 'get_value'))
                if value is None:
                    value = as_float(safe_get(need, 'value'))
                maximum = as_float(safe_call(need, 'get_max_value'))
                if maximum is None:
                    maximum = as_float(safe_get(need, 'max_value'), 100.0) or 100.0
                minimum = 0.0
                percent = None
                if value is not None and maximum > minimum:
                    percent = round(max(0.0, min(100.0, (value - minimum) / (maximum - minimum) * 100.0)), 1)
                out.append({
                    'id': str(raw_name),
                    'name': _strip_prefix(raw_name, _NEED_PREFIXES),
                    'value': round(value, 2) if value is not None else None,
                    'min': minimum,
                    'max': maximum,
                    'percent': percent,
                })
            except Exception:
                continue
        return out

    def _buffs(self, sim_info):
        raw = safe_get(sim_info, 'Buffs')
        if raw is None:
            raw = safe_call(sim_info, 'get_all_buffs')
        if raw is None:
            manager = safe_get(sim_info, 'buff_manager')
            if manager is not None:
                raw = safe_get(manager, 'all_buffs', 'buffs', '_buffs')
        if raw is None:
            return []
        try:
            values = list(raw.values()) if isinstance(raw, dict) else list(raw)
        except Exception:
            return []
        out = []
        for buff in values:
            try:
                buff_type = safe_get(buff, 'buff_type') or type(buff)
                raw_name = safe_get(buff_type, '__name__') or str(buff_type)
                entry = {
                    'id': str(raw_name),
                    'name': _strip_prefix(raw_name, ('buff_',)),
                    'time_left': to_jsonable(safe_call(buff, 'get_time_left')),
                    'count': to_jsonable(safe_get(buff, 'count', 'stack_count')),
                }
                mood_type = safe_get(buff_type, 'mood_type')
                if mood_type is not None:
                    entry['mood'] = _strip_prefix(safe_get(mood_type, '__name__') or str(mood_type), ('mood_',))
                out.append(entry)
            except Exception:
                continue
        return out

    def _mood(self, sim_info):
        mood = safe_call(sim_info, 'get_mood')
        if mood is None:
            mood = safe_get(sim_info, 'mood', 'mood_type')
        if mood is None:
            return {'id': None, 'name': None, 'intensity': None}
        raw_name = safe_get(mood, '__name__') or str(mood)
        intensity = safe_call(sim_info, 'get_mood_intensity')
        return {
            'id': str(raw_name),
            'name': _strip_prefix(raw_name, ('mood_',)),
            'intensity': to_jsonable(intensity),
        }

    def _funds(self, sim_info):
        household = safe_get(sim_info, 'household')
        funds = safe_get(household, 'funds')
        money = safe_get(funds, 'money', 'funds')
        return {
            'household_id': to_jsonable(safe_get(household, 'id')),
            'money': to_jsonable(money),
        }

    def _interaction_brief(self, interaction):
        affordance = safe_get(interaction, 'affordance')
        itype = affordance or safe_get(interaction, 'interaction_type') or type(interaction)
        raw_name = safe_get(itype, '__name__') or str(itype)
        target = safe_get(interaction, 'target')
        target_name = None
        target_id = None
        if target is not None:
            target_id = to_jsonable(safe_get(target, 'id'))
            if flag(target, 'is_sim'):
                target_info = safe_get(target, 'sim_info')
                target_name = self._sim_name(target_info) if target_info is not None else type(target).__name__
            else:
                target_name = type(target).__name__
        return {
            'id': to_jsonable(safe_get(interaction, 'id')),
            'name': _strip_prefix(raw_name, ('interaction_',)),
            'target': target_name,
            'target_id': target_id,
            'is_running': flag(interaction, 'running', 'is_running'),
            'user_directed': flag(interaction, 'is_user_directed'),
        }

    def _queue_items(self, sim_info):
        sim = self._sim_instance(sim_info)
        if sim is None:
            return []
        out = []
        seen = set()
        # sim.queue yields running first then queued; sim.si_state holds running supers.
        for attr in ('queue', 'si_state'):
            try:
                items = list(getattr(sim, attr) or [])
            except Exception:
                items = []
            for interaction in items:
                try:
                    key = id(interaction)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(self._interaction_brief(interaction))
                except Exception:
                    continue
        return out

    def _careers(self, sim_info):
        tracker = safe_get(sim_info, 'career_tracker')
        if tracker is None:
            return []
        careers = safe_get(tracker, 'careers')
        if careers is None:
            return []
        try:
            values = list(careers.values()) if isinstance(careers, dict) else list(careers)
        except Exception:
            return []
        out = []
        for career in values:
            try:
                name = safe_get(career, 'name') or type(career).__name__
                out.append({
                    'name': str(name),
                    'level': to_jsonable(safe_get(career, 'current_level', 'level')),
                    'level_name': to_jsonable(safe_call(career, 'get_career_level_name')
                                              or safe_get(career, 'current_level_name')),
                    'at_work': to_jsonable(safe_get(career, 'is_at_work', 'at_work')),
                })
            except Exception:
                continue
        return out

    def _raw_trait_names(self, sim_info):
        """Every equipped trait (raw name, ``trait_`` stripped), plumbing included."""
        raw = None
        tracker = safe_get(sim_info, 'trait_tracker')
        if tracker is not None:
            raw = safe_get(tracker, 'equipped_traits')
        if raw is None:
            raw = safe_call(sim_info, 'get_traits')
        if raw is None:
            raw = safe_get(sim_info, 'traits')
        names = []
        try:
            for trait in (raw or []):
                raw_name = safe_get(trait, '__name__') or type(trait).__name__
                name = _strip_prefix(raw_name, ('trait_',))
                if name and name not in names:
                    names.append(name)
        except Exception:
            return names
        return names

    def _traits(self, sim_info):
        """Personality/reward traits, without hidden, gender, occult or mod plumbing."""
        out = []
        for name in self._raw_trait_names(sim_info):
            if not name or _is_noise_trait(name):
                continue
            if name not in out:
                out.append(name)
        return out

    def _occult(self, sim_info):
        """Occult type (WEREWOLF / VAMPIRE / WITCH / ...), or None for plain humans."""
        labels = []
        for attr in ('current_occult_types', 'occult_types'):
            value = safe_get(sim_info, attr)
            if value is None:
                continue
            try:
                number = int(value)
            except Exception:
                number = 0
            if number:
                for bit, label in _OCCULT_FLAGS:
                    if number & bit and label not in labels:
                        labels.append(label)
                if labels:
                    break
        if labels:
            return '+'.join(labels)
        # trait fallback: OccultWerewolf / OccultVampire / OccultWitch ... but not
        # the plumbing traits Occult_NoOccult or OccultWerewolf_Temperaments_*.
        for raw in self._raw_trait_names(sim_info):
            text = str(raw)
            if not _compact(text).startswith('occult'):
                continue
            rest = text[len('Occult'):] if text[:6].lower() == 'occult' else text
            token = rest.lstrip('_').split('_', 1)[0]
            mapped = _OCCULT_TRAIT_TYPES.get(token.lower())
            if mapped and mapped not in labels:
                labels.append(mapped)
        if labels:
            return '+'.join(labels)
        if flag(sim_info, 'is_ghost'):
            return 'GHOST'
        return None

    def _aspiration(self, sim_info):
        out = {'primary': None, 'satisfaction_points': None}
        aspiration = safe_get(sim_info, 'primary_aspiration')
        if aspiration is None:
            aspiration = safe_get(sim_info, 'aspiration')
        if aspiration is not None:
            out['primary'] = _tuning_name(aspiration)
        points = safe_call(sim_info, 'get_satisfaction_points')
        if points is None:
            points = safe_call(sim_info, 'get_whim_bucks')
        if points is not None:
            out['satisfaction_points'] = to_jsonable(points)
        return out

    def _skills(self, sim_info, limit=30):
        """Learned, non-hidden skills (level > 0), highest first."""
        raw = safe_call(sim_info, 'all_skills')
        if raw is None:
            tracker = safe_get(sim_info, 'skill_tracker')
            if tracker is not None:
                raw = tracker
        if raw is None:
            return []
        try:
            values = list(raw)
        except Exception:
            return []
        out = []
        for skill in values:
            try:
                stat_type = safe_get(skill, 'stat_type')
                raw_name = safe_get(stat_type, '__name__') or type(skill).__name__
                raw_name = _strip_prefix(raw_name, ('statistic_skill_', 'skill_'))
                if raw_name.startswith('Hidden_'):
                    continue
                if flag(stat_type, 'is_hidden', 'hidden'):
                    continue
                name = _strip_prefix(raw_name, _SKILL_PREFIXES)
                level = safe_call(skill, 'get_user_value')
                if level is None:
                    level = safe_get(skill, 'level')
                try:
                    level = int(level)
                except Exception:
                    continue
                if level <= 0:
                    continue
                entry = {'name': name, 'level': level}
                value = as_float(safe_call(skill, 'get_value'))
                if value is not None:
                    entry['value'] = round(value, 1)
                max_level = safe_get(stat_type, 'max_level')
                if max_level is not None:
                    entry['max_level'] = to_jsonable(max_level)
                out.append(entry)
            except Exception:
                continue
        out.sort(key=lambda item: (-item.get('level', 0), str(item.get('name'))))
        return out[:limit]

    def _preferences(self, sim_info, gender=None):
        """Orientation, gender options and WickedWhims preferences, read from traits."""
        names = self._raw_trait_names(sim_info)
        attracted = {}
        woohoo = {}
        exploring = None
        orientation_traits = []
        gender_options = {}
        ww_traits = []
        turn_ons = {}
        turn_offs = {}
        for raw in names:
            compact = _compact(raw)
            low = str(raw).lower()
            if 'attractedto' in compact:
                key, value = _parse_gender_interest(compact.split('attractedto', 1)[1])
                if key in ('male', 'female'):
                    attracted[key] = value
                    orientation_traits.append(raw)
                    continue
            if 'woohoointerest' in compact:
                key, value = _parse_gender_interest(compact.split('woohoointerest', 1)[1])
                if key in ('male', 'female'):
                    woohoo[key] = value
                    orientation_traits.append(raw)
                    continue
            if 'sexualityexploring' in compact:
                exploring = 'notexploring' not in compact
                orientation_traits.append(raw)
                continue
            if compact.startswith('genderoptions'):
                rest = _strip_prefix(raw, ('genderoptions_', 'genderoptions'))
                parts = [p for p in rest.split('_') if p]
                if parts:
                    key = parts[0].lower()
                    value = '_'.join(parts[1:]).lower() if len(parts) > 1 else True
                    gender_options[key] = value
                continue
            if low.startswith('attraction_') and ('_turn_on' in low or '_turn_off' in low):
                body = low[len('attraction_'):]
                if body.endswith('_turn_on'):
                    action, body = 'turn_on', body[:-len('_turn_on')]
                else:
                    action, body = 'turn_off', body[:-len('_turn_off')]
                parts = [p for p in body.split('_') if p]
                if parts:
                    bucket = turn_ons if action == 'turn_on' else turn_offs
                    category = parts[0]
                    rest = parts[1:]
                    if category in ('hair', 'outfit', 'romance', 'skill') and len(rest) >= 2:
                        category = category + '_' + rest[0]
                        rest = rest[1:]
                    bucket.setdefault(category, [])
                    value = '_'.join(rest) if rest else 'true'
                    if value not in bucket[category]:
                        bucket[category].append(value)
                continue
            if compact.startswith('ww') or 'wickedwhims' in compact or low.startswith('turbodriver'):
                if raw not in ww_traits:
                    ww_traits.append(raw)
        orientation = None
        if attracted:
            male = attracted.get('male')
            female = attracted.get('female')
            if male and female:
                orientation = 'BISEXUAL'
            elif male is False and female is False:
                orientation = 'NONE'
            elif male and female is not True:
                if gender == 'MALE':
                    orientation = 'HOMOSEXUAL'
                elif gender == 'FEMALE':
                    orientation = 'HETEROSEXUAL'
            elif female and male is not True:
                if gender == 'MALE':
                    orientation = 'HETEROSEXUAL'
                elif gender == 'FEMALE':
                    orientation = 'HOMOSEXUAL'
        return {
            'orientation': orientation,
            'attracted_to': {'male': attracted.get('male'), 'female': attracted.get('female')},
            'woohoo_interests': {'male': woohoo.get('male'), 'female': woohoo.get('female')},
            'exploring_sexuality': exploring,
            'gender_options': gender_options,
            'wickedwhims_traits': ww_traits,
            'attraction': {'turn_ons': turn_ons, 'turn_offs': turn_offs},
            'orientation_traits': orientation_traits,
        }

    def _cas_part_name(self, part_id):
        """Readable CAS part name.

        Shipping builds disable the namemap lookup inside
        ``outfit_utils.get_cas_part_name`` (it is debug-gated and returns
        ``str(part_id)`` instead), so anything that is just the numeric id is
        reported as unknown instead of masquerading as a name.
        """
        try:
            pid = int(part_id)
        except Exception:
            return None
        try:
            from sims.outfits.outfit_utils import get_cas_part_name
            name = get_cas_part_name(pid)
            if name:
                text = str(name).strip()
                if text and not text.lower().startswith('0x') and text != str(pid):
                    return text
        except Exception:
            pass
        return None

    def _body_type_label(self, value):
        label = _enum_label(value, 'sims.outfits.outfit_enums', 'BodyType')
        if label:
            return label
        if value is None:
            return None
        return str(value)

    def _outfit(self, sim_info):
        """Current outfit category/index and the CAS parts it is made of."""
        out = {'category': None, 'index': None, 'parts': []}
        current = safe_call(sim_info, 'get_current_outfit')
        category = index = None
        try:
            if current is not None:
                category, index = current[0], current[1]
        except Exception:
            category = index = None
        if category is not None:
            # get_current_outfit() returns plain ints from the sim proto.
            label = _enum_label(category, 'sims.outfits.outfit_enums', 'OutfitCategory')
            if label is None:
                try:
                    label = _OUTFIT_CATEGORY_NAMES.get(int(category))
                except Exception:
                    label = None
            out['category'] = label
        try:
            out['index'] = int(index) if index is not None else None
        except Exception:
            out['index'] = to_jsonable(index)
        if category is None or index is None:
            return out
        data = safe_call(sim_info, 'get_outfit', args=(category, index))
        payload = None
        candidates = list(data) if isinstance(data, (tuple, list)) else [data]
        for item in candidates:
            if item is not None and safe_get(item, 'part_ids') is not None:
                payload = item
                break
        if payload is None:
            return out
        try:
            part_ids = list(safe_get(payload, 'part_ids') or [])
        except Exception:
            part_ids = []
        body_types = safe_get(payload, 'body_types', 'body_types_list')
        try:
            body_types = list(body_types) if body_types is not None else []
        except Exception:
            body_types = []
        parts = []
        for i, part_id in enumerate(part_ids[:120]):
            body_type = body_types[i] if i < len(body_types) else None
            parts.append({
                'body_type': self._body_type_label(body_type),
                'part_id': to_jsonable(part_id),
                'name': self._cas_part_name(part_id),
            })
        out['parts'] = parts
        return out

    def _facial_blob(self, sim_info):
        """Parsed BlobSimFacialCustomizationData from sim_info.facial_attributes."""
        raw = safe_get(sim_info, 'facial_attributes')
        if raw is None:
            return None
        # Already a message (tests / future API): body_modifiers is reachable.
        if safe_get(raw, 'body_modifiers') is not None or safe_get(raw, 'face_modifiers') is not None:
            return raw
        if not isinstance(raw, (bytes, bytearray)):
            return None
        try:
            from protocolbuffers import PersistenceBlobs_pb2
            blob = PersistenceBlobs_pb2.BlobSimFacialCustomizationData()
            blob.ParseFromString(bytes(raw))
            return blob
        except Exception:
            return None

    def _modifier_map(self, entries):
        """{key: amount} for the non-zero sliders of one facial-blob field."""
        out = {}
        try:
            for entry in (entries or []):
                key = safe_get(entry, 'key')
                amount = as_float(safe_get(entry, 'amount'))
                if key is None or amount is None or abs(amount) <= 1e-6:
                    continue
                out[str(to_jsonable(key))] = round(amount, 4)
        except Exception:
            return out
        return out

    def _physique(self, sim_info):
        """Body blend values: HEAVY / FIT / LEAN / BONY / PREGNANT / hips / waist."""
        raw = safe_get(sim_info, 'physique')
        if raw is None:
            return {}
        try:
            values = [float(part) for part in str(raw).split(',') if part.strip() != '']
        except Exception:
            return {}
        out = {}
        for i, value in enumerate(values):
            if abs(value) <= 1e-6:
                continue
            name = _BODY_BLEND_TYPES[i] if i < len(_BODY_BLEND_TYPES) else 'BLEND_%d' % i
            out[name] = round(value, 4)
        return out

    def _height(self, sim_info):
        """Explicit height value if some mod exposes one (the base game has none)."""
        for attr in ('height', 'get_height'):
            value = safe_get(sim_info, attr)
            if callable(value):
                try:
                    value = value()
                except Exception:
                    value = None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return {'value': round(float(value), 3), 'source': 'sim_info.%s' % attr}
        return None

    def _appearance(self, sim_info, sim=None):
        out = {}
        skin = safe_get(sim_info, 'skin_tone')
        if skin is not None:
            out['skin_tone'] = to_jsonable(skin)
        shift = safe_get(sim_info, 'skin_tone_val_shift', 'skin_tone_shift')
        if shift is not None:
            out['skin_tone_shift'] = to_jsonable(shift)
        physique = self._physique(sim_info)
        if physique:
            out['physique'] = physique
        blob = self._facial_blob(sim_info)
        if blob is not None:
            for field in ('body_modifiers', 'face_modifiers',
                          'aged_body_modifiers', 'aged_face_modifiers'):
                values = self._modifier_map(safe_get(blob, field))
                if values:
                    out[field] = values
            try:
                sculpts = [to_jsonable(item) for item in (safe_get(blob, 'sculpts') or [])]
            except Exception:
                sculpts = []
            if sculpts:
                out['sculpts'] = sculpts[:200]
        height = self._height(sim_info)
        if height:
            out['height'] = height
        voice = {}
        for key, attrs in (('pitch', ('voice_pitch',)),
                           ('actor', ('voice_actor',)),
                           ('effect', ('voice_effect',))):
            value = safe_get(sim_info, *attrs)
            if value is not None:
                voice[key] = to_jsonable(value)
        if voice:
            out['voice'] = voice
        return out

    def _pregnancy(self, sim_info):
        value = safe_get(sim_info, 'is_pregnant')
        if value is None:
            return None
        try:
            pregnant = bool(value() if callable(value) else value)
        except Exception:
            return None
        if not pregnant:
            return {'pregnant': False}
        tracker = safe_get(sim_info, 'pregnancy_tracker')
        progress = safe_call(tracker, 'get_pregnancy_progress')
        out = {'pregnant': True}
        if progress is not None:
            out['progress'] = to_jsonable(progress)
        return out

    def _romance_track(self):
        try:
            from relationships.relationship_track import RelationshipTrack
            return getattr(RelationshipTrack, 'ROMANCE_TRACK', None)
        except Exception:
            return None

    def _relationship_scores(self, sim_info, target_id):
        """(friendship, romance) between *sim_info* and *target_id*, or (None, None)."""
        tracker = safe_get(sim_info, 'relationship_tracker')
        if tracker is None or target_id is None:
            return None, None
        # The game signature is get_relationship_score(sim_id, track=FRIENDSHIP_TRACK);
        # some builds/tests want the track as a second positional argument.
        friendship = None
        single_ok = False
        try:
            friendship = tracker.get_relationship_score(target_id)
            single_ok = True
        except Exception:
            single_ok = False
        if not single_ok:
            try:
                friendship = tracker.get_relationship_score(target_id, 0)
            except Exception:
                friendship = None
        romance = None
        track = self._romance_track()
        if track is not None:
            try:
                romance = tracker.get_relationship_score(target_id, track=track)
            except Exception:
                romance = None
        if romance is None and not single_ok:
            try:
                romance = tracker.get_relationship_score(target_id, 1)
            except Exception:
                romance = None
        return _round_score(friendship), _round_score(romance)

    def _relationship_bits(self, tracker, target_id, limit=16):
        raw = safe_call(tracker, 'get_all_bits', args=(target_id,))
        out = []
        try:
            for bit in (raw or ()):
                name = bit if isinstance(bit, str) else _tuning_name(bit)
                if not name:
                    continue
                name = _strip_prefix(name, ('relationship_bit_', 'relbit_'))
                if name and name not in out:
                    out.append(name)
        except Exception:
            return out
        return out[:limit]

    def _relationship_compatibility(self, tracker, target_id):
        """{'level', 'score'} compatibility between the sim and *target_id*, or None."""
        level = safe_call(tracker, 'get_compatibility_level', args=(target_id,))
        score = safe_call(tracker, 'get_compatibility_score', args=(target_id,))
        if level is None and score is None:
            return None
        name = getattr(level, 'name', None)
        if not isinstance(name, str) or not name:
            name = None
            if level is not None:
                try:
                    name = str(level).rsplit('.', 1)[-1].upper()
                except Exception:
                    name = None
        return {'level': name, 'score': _round_score(score)}

    def _relationships(self, sim_info, limit=15):
        """Known relationships sorted by |friendship| + |romance|, most significant first."""
        tracker = safe_get(sim_info, 'relationship_tracker')
        manager = self._sim_info_manager()
        if tracker is None or manager is None:
            return []
        my_id = safe_get(sim_info, 'sim_id', 'id')
        active_household = self._active_household()
        rows = []
        try:
            entries = list(tracker)
        except Exception:
            entries = []
        for relation in entries:
            try:
                target_id = None
                get_other = safe_get(relation, 'get_other_sim_id')
                if callable(get_other) and my_id is not None:
                    try:
                        target_id = get_other(my_id)
                    except Exception:
                        target_id = None
                if target_id is None:
                    target_id = safe_get(relation, 'target_sim_id', 'sim_id')
                if target_id is None or (my_id is not None and str(target_id) == str(my_id)):
                    continue
                info = safe_call(manager, 'get', args=(target_id,))
                if info is None:
                    continue
                friendship, romance = self._relationship_scores(sim_info, target_id)
                depth = _round_score(safe_call(tracker, 'get_relationship_depth', args=(target_id,)))
                if friendship is None and romance is None and depth is None:
                    continue
                summary = self._sim_summary(info, active_household)
                entry = {
                    'sim_id': str(target_id),
                    'name': summary.get('name'),
                    'gender': summary.get('gender'),
                    'age': summary.get('age'),
                    'species': summary.get('species'),
                    'friendship': friendship,
                    'romance': romance,
                    'depth': depth,
                    'is_household': summary.get('is_household'),
                }
                compatibility = self._relationship_compatibility(tracker, target_id)
                if compatibility is not None:
                    entry['compatibility'] = compatibility
                bits = self._relationship_bits(tracker, target_id)
                if bits:
                    entry['bits'] = bits
                    labels = _relationship_labels(bits)
                    if any(labels.values()):
                        entry['labels'] = labels
                rows.append(entry)
            except Exception:
                continue
        rows.sort(key=lambda item: -(abs(item.get('friendship') or 0) + abs(item.get('romance') or 0)))
        return rows[:limit]

    def _family_entry(self, sim_id, group, manager, active_household, genealogy):
        info = safe_call(manager, 'get', args=(sim_id,)) if manager is not None else None
        summary = self._sim_summary(info, active_household) if info is not None else {}
        relation = None
        bit = safe_call(genealogy, 'get_family_relationship_bit', args=(sim_id,))
        bit_name = _tuning_name(bit) if bit is not None else None
        if bit_name:
            labels = _relationship_labels([bit_name]).get('family') or []
            if labels:
                relation = labels[0]
        if not relation:
            relation = _FAMILY_GROUP_RELATIONS.get(group, group)
        return {
            'sim_id': str(sim_id),
            'name': summary.get('name'),
            'relation': relation,
            'gender': summary.get('gender'),
            'age': summary.get('age'),
            'species': summary.get('species'),
            'is_household': summary.get('is_household'),
        }

    def _family(self, sim_info):
        """Genealogy-derived relatives grouped by relation.

        ``sim_info.genealogy`` keeps every family link even when the relative is
        not in the relationship tracker (never met) or has no sim_info loaded
        any more, so this is a superset of the ``family_*`` bits in
        ``relationships``.  Returns ``{parents, children, siblings,
        grandparents, other}`` (empty groups omitted) or ``None``.
        """
        genealogy = safe_get(sim_info, 'genealogy', '_genealogy_tracker')
        if genealogy is None:
            return None
        my_id = safe_get(sim_info, 'sim_id', 'id')
        manager = self._sim_info_manager()
        active_household = self._active_household()

        def ids_of(*names):
            for name in names:
                fn = safe_get(genealogy, name)
                if callable(fn):
                    try:
                        return list(fn())
                    except Exception:
                        continue
            return []

        groups = (
            ('parents', ids_of('get_parent_sim_ids', 'get_parent_sim_ids_gen')),
            ('children', ids_of('get_children_sim_ids_gen', 'get_children_sim_ids')),
            ('siblings', ids_of('get_siblings_sim_ids_gen', 'get_siblings_sim_ids')),
            ('grandparents', ids_of('get_grandparent_sim_ids_gen', 'get_grandparent_sim_ids')),
        )
        seen = set()
        if my_id is not None:
            seen.add(str(my_id))
        out = {}
        for group, ids in groups:
            rows = []
            for sid in ids:
                key = str(sid)
                if key in seen:
                    continue
                seen.add(key)
                rows.append(self._family_entry(sid, group, manager, active_household, genealogy))
            if rows:
                out[group] = rows
        others = []
        for sid in ids_of('get_family_sim_ids_gen', 'get_family_sim_ids'):
            key = str(sid)
            if key in seen:
                continue
            seen.add(key)
            others.append(self._family_entry(sid, 'other', manager, active_household, genealogy))
        if others:
            out['other'] = others
        return out

    def _object_entry(self, obj, origin=None, with_affordances=False):
        definition = safe_get(obj, 'definition')
        type_name = type(obj).__name__
        raw_name = safe_get(definition, 'name') or safe_get(definition, '__name__')
        if not isinstance(raw_name, str) or not raw_name:
            raw_name = type_name
        name = _strip_prefix(raw_name, _OBJECT_PREFIXES)
        room = None
        try:
            room_obj = safe_call(obj, 'get_room')
            if room_obj is None:
                room_obj = safe_get(obj, 'room')
            if room_obj is not None:
                room = to_jsonable(safe_get(room_obj, 'id'))
        except Exception:
            room = None
        level = safe_get(obj, 'level')
        if level is None:
            surface = safe_get(obj, 'routing_surface')
            level = safe_get(surface, 'secondary_id')
        pos = vec3(safe_get(obj, 'position'))
        entry = {
            'object_id': to_jsonable(safe_get(obj, 'id')),
            'name': name,
            'type': type_name,
            'def_id': to_jsonable(safe_get(definition, 'id')),
            'position': pos,
            'level': to_jsonable(level),
            'room': room,
            'distance': _distance(origin, pos),
        }
        if with_affordances:
            names = []
            try:
                for aff in (safe_get(obj, '_super_affordances') or ()):
                    aff_name = safe_get(aff, '__name__')
                    if aff_name:
                        names.append(str(aff_name))
            except Exception:
                pass
            entry['super_affordances'] = names[:40]
        return entry

    def _nearby_objects(self, sim_info, limit=30):
        try:
            manager = self._services().object_manager()
        except Exception:
            return []
        if manager is None:
            return []
        origin = vec3(safe_get(sim_info, 'position'))
        objects = self._all_objects(manager)
        out = []
        for obj in objects:
            try:
                if safe_get(obj, 'sim_info') is not None or type(obj).__name__ == 'Sim':
                    continue
                entry = self._object_entry(obj, origin=origin, with_affordances=False)
                out.append({'object_id': entry['object_id'], 'name': entry['name'],
                            'position': entry['position'], 'distance': entry['distance']})
            except Exception:
                continue
        out.sort(key=lambda item: (item['distance'] is None,
                                   item['distance'] if item['distance'] is not None else 0.0))
        return out[:limit]

    def _all_objects(self, manager):
        try:
            get_all = getattr(manager, 'get_all', None)
            if callable(get_all):
                return list(get_all())
        except Exception:
            pass
        try:
            return list(manager.values())
        except Exception:
            return []

    def list_objects(self, query=None, near_sim_id=None, radius=10.0, limit=80):
        ready, _zone_id, _lot_id, _zone = self._zone_info()
        if not ready:
            raise BridgeError(ErrorCode.GAME_NOT_READY,
                              'the game is not in a running zone (main menu, loading screen or a modal window)', 503)
        try:
            manager = self._services().object_manager()
        except Exception:
            manager = None
        if manager is None:
            return {'count': 0, 'total_matching': 0, 'objects': []}
        q = str(query).lower() if query else None
        center = None
        if near_sim_id not in (None, ''):
            near_info = self._find_sim(near_sim_id)
            if near_info is None:
                raise BridgeError(ErrorCode.SIM_NOT_FOUND,
                                  'no sim with id or name %r in the current zone' % (near_sim_id,), 404)
            near_sim = self._sim_instance(near_info)
            center = vec3(safe_get(near_sim, 'position')) if near_sim is not None else None
            if center is None:
                center = vec3(safe_get(near_info, 'position'))
        try:
            radius_f = float(radius)
        except Exception:
            radius_f = 10.0
        try:
            limit_i = max(1, int(limit))
        except Exception:
            limit_i = 80
        out = []
        total = 0
        for obj in self._all_objects(manager):
            try:
                if safe_get(obj, 'sim_info') is not None or type(obj).__name__ == 'Sim':
                    continue
                type_name = type(obj).__name__
                def_name = safe_get(safe_get(obj, 'definition'), 'name')
                if q and q not in type_name.lower() and q not in str(def_name or '').lower():
                    continue
                on_lot = safe_call(obj, 'is_on_active_lot')
                if on_lot is False:
                    continue
                entry = self._object_entry(obj, origin=center, with_affordances=True)
                if center is not None and entry['distance'] is not None and entry['distance'] > radius_f:
                    continue
                total += 1
                if len(out) < limit_i:
                    out.append(entry)
            except Exception:
                continue
        if center is not None:
            out.sort(key=lambda item: (item['distance'] is None, item['distance'] or 0.0))
        return {'count': len(out), 'total_matching': total, 'objects': out}

    def _nearby_sims(self, sim_info, radius=15.0):
        origin = vec3(safe_get(sim_info, 'position'))
        _ready, zone_id, _lot_id, _zone = self._zone_info()
        my_id = safe_get(sim_info, 'sim_id', 'id')
        out = []
        for other in self._iter_sims(self._sim_info_manager()):
            try:
                if not self._in_zone(other, zone_id):
                    continue
                oid = safe_get(other, 'sim_id', 'id')
                if oid is not None and str(oid) == str(my_id):
                    continue
                dist = _distance(origin, vec3(safe_get(other, 'position')))
                if dist is None or dist > radius:
                    continue
                friendship, romance = self._relationship_scores(sim_info, oid)
                out.append({'sim_id': str(oid), 'name': self._sim_name(other), 'distance': dist,
                            'friendship': friendship, 'romance': romance})
            except Exception:
                continue
        out.sort(key=lambda item: item['distance'])
        return out[:20]

    # ------------------------------------------------------------------ writes
    def run_cheat(self, command):
        if not isinstance(command, str) or not command.strip():
            raise BridgeError(ErrorCode.BAD_REQUEST, 'command must be a non-empty string', 400)
        command = command.strip()
        try:
            import sims4.commands as commands_mod
        except Exception as exc:
            raise BridgeError(ErrorCode.CHEAT_FAILED, 'sims4.commands is not available: %s' % exc, 500)
        captured = []
        original_output = getattr(commands_mod, 'output', None)
        original_cheat_output = getattr(commands_mod, 'cheat_output', None)

        def _capture(text, *args, **kwargs):
            try:
                captured.append(str(text))
            except Exception:
                pass
            for original in (original_output, original_cheat_output):
                if callable(original):
                    try:
                        original(text, *args, **kwargs)
                    except Exception:
                        pass

        patched = False
        try:
            commands_mod.output = _capture
            commands_mod.cheat_output = _capture
            patched = True
        except Exception:
            patched = False
        conn = self._connection_id()
        accepted = None
        error_text = None
        try:
            # Most console cheats are silently ignored unless testing cheats are on.
            if not command.lower().startswith('testingcheats'):
                try:
                    commands_mod.execute('testingcheats true', conn)
                except Exception:
                    pass
            try:
                accepted = commands_mod.execute(command, conn)
            except TypeError:
                try:
                    accepted = commands_mod.execute(command)
                except Exception as exc:
                    error_text = '%s: %s' % (type(exc).__name__, exc)
            except Exception as exc:
                error_text = '%s: %s' % (type(exc).__name__, exc)
        finally:
            if patched:
                try:
                    commands_mod.output = original_output
                    commands_mod.cheat_output = original_cheat_output
                except Exception:
                    pass
        if error_text is not None:
            raise BridgeError(ErrorCode.CHEAT_FAILED, error_text, 500)
        return {
            'command': command,
            'accepted': True if accepted is None else bool(accepted),
            'output': '\n'.join(captured)[:4000],
        }

    def notify(self, text, title=None):
        if not isinstance(text, str) or not text.strip():
            raise BridgeError(ErrorCode.BAD_REQUEST, 'text must be a non-empty string', 400)
        title = title or 'S4 Bridge'
        try:
            import services
            from ui.ui_dialog_notification import UiDialogNotification
            from sims4.localization import LocalizationHelperTuning
        except Exception as exc:
            raise BridgeError(ErrorCode.NOTIFY_FAILED, 'notification API unavailable: %s' % exc, 500)
        try:
            sim_info = None
            try:
                sim_info = services.active_sim_info()
            except Exception:
                sim_info = None
            dialog = UiDialogNotification.TunableFactory().default(
                sim_info,
                text=lambda *args, **kwargs: LocalizationHelperTuning.get_raw_text(text),
                title=lambda *args, **kwargs: LocalizationHelperTuning.get_raw_text(title),
            )
            dialog.show_dialog()
        except Exception as exc:
            raise BridgeError(ErrorCode.NOTIFY_FAILED, '%s: %s' % (type(exc).__name__, exc), 500)
        return {'shown': True, 'title': title, 'text': text}

    # ------------------------------------------------------------------ interactions
    def _interaction_manager(self):
        import services
        import sims4.resources
        return services.get_instance_manager(sims4.resources.Types.INTERACTION)

    def resolve_affordance(self, spec):
        """Resolve a tuning guid (int/str), exact tuning name, or fuzzy name -> (affordance, how)."""
        if spec is None or (isinstance(spec, str) and not spec.strip()):
            raise BridgeError(ErrorCode.BAD_REQUEST, 'affordance / tuning_id must be a non-empty string or integer', 400)
        try:
            manager = self._interaction_manager()
        except Exception as exc:
            raise BridgeError(ErrorCode.INTERACT_FAILED, 'interaction instance manager unavailable: %s' % exc, 500)
        if isinstance(spec, int) or (isinstance(spec, str) and spec.strip().lstrip('-').isdigit()):
            try:
                aff = manager.get(int(spec))
            except Exception:
                aff = None
            if aff is not None:
                return aff, 'guid'
        name = str(spec).strip()
        try:
            types = list(manager.types.values())
        except Exception:
            types = []
        for aff in types:
            if getattr(aff, '__name__', None) == name:
                return aff, 'exact'
        low = name.lower()
        for aff in types:
            if (getattr(aff, '__name__', None) or '').lower() == low:
                return aff, 'exact_ci'
        matches = [aff for aff in types if low in (getattr(aff, '__name__', None) or '').lower()]
        if matches:
            matches.sort(key=lambda aff: len(getattr(aff, '__name__', '') or ''))
            return matches[0], 'fuzzy'
        raise BridgeError(ErrorCode.AFFORDANCE_NOT_FOUND,
                          'no interaction tuning matches %r (try GET /objects to see what the lot offers)' % (spec,), 404)

    def _make_pick(self, target):
        try:
            from server.pick_info import PickInfo, PickType
            if getattr(target, 'is_sim', False):
                pick_type = PickType.PICK_SIM
            elif getattr(target, 'is_terrain', False):
                pick_type = PickType.PICK_TERRAIN
            else:
                pick_type = PickType.PICK_OBJECT
            return PickInfo(pick_type=pick_type, target=target, location=target.position,
                            routing_surface=getattr(target, 'routing_surface', None))
        except Exception:
            return None

    def _make_context(self, sim, target=None, priority='high', insert='next'):
        from interactions.context import InteractionContext, QueueInsertStrategy
        from interactions import priority as prio_mod
        prio_enum = getattr(prio_mod, 'Priority', None)
        pri_map = {
            'low': getattr(prio_enum, 'Low', 1),
            'high': getattr(prio_enum, 'High', 2),
            'critical': getattr(prio_enum, 'Critical', 3),
        }
        pri = pri_map.get(str(priority).lower(), pri_map['high'])
        strategy_map = {
            'next': getattr(QueueInsertStrategy, 'NEXT', 1),
            'first': getattr(QueueInsertStrategy, 'FIRST', 2),
            'last': getattr(QueueInsertStrategy, 'LAST', 0),
        }
        strategy = strategy_map.get(str(insert).lower(), strategy_map['next'])
        source = getattr(InteractionContext, 'SOURCE_SCRIPT_WITH_USER_INTENT', None)
        if source is None:
            from interactions.context import InteractionSource
            source = getattr(InteractionSource, 'SCRIPT_WITH_USER_INTENT', 10)
        pick = self._make_pick(target) if target is not None else None
        client = self._first_client()
        if client is not None and pick is not None:
            try:
                ctx = client.create_interaction_context(sim, pick=pick)
                ctx.priority = pri
                return ctx
            except Exception:
                pass
        return InteractionContext(sim, source, pri, insert_strategy=strategy, pick=pick)

    def _find_target_for_affordance(self, affordance, sim):
        """Nearest object on the active lot that offers *affordance* (used when no target is given)."""
        try:
            manager = self._services().object_manager()
        except Exception:
            manager = None
        if manager is None:
            return None
        aff_name = safe_get(affordance, '__name__') or ''
        origin = vec3(safe_get(sim, 'position'))
        best = None
        best_dist = None
        for obj in self._all_objects(manager):
            try:
                if safe_get(obj, 'sim_info') is not None or type(obj).__name__ == 'Sim':
                    continue
                offers = False
                for aff in (safe_get(obj, '_super_affordances') or ()):
                    if aff is affordance or (aff_name and (safe_get(aff, '__name__') or '') == aff_name):
                        offers = True
                        break
                if not offers:
                    continue
                if safe_call(obj, 'is_on_active_lot') is False:
                    continue
                dist = _distance(origin, vec3(safe_get(obj, 'position')))
                if best is None or (dist is not None and (best_dist is None or dist < best_dist)):
                    best = obj
                    best_dist = dist
            except Exception:
                continue
        return best

    def _resolve_target(self, sim, target_id):
        if target_id in (None, '', 'self', 'me'):
            return sim
        try:
            tid = int(target_id)
        except (TypeError, ValueError):
            tid = None
        if tid is not None:
            obj = None
            try:
                obj = self._services().object_manager().get(tid)
            except Exception:
                obj = None
            if obj is not None:
                return obj
            info = None
            try:
                info = self._services().sim_info_manager().get(tid)
            except Exception:
                info = None
            if info is not None:
                inst = self._sim_instance(info)
                if inst is not None:
                    return inst
            raise BridgeError(ErrorCode.TARGET_NOT_FOUND, 'unknown target id %r' % (target_id,), 404)
        # name based target: a sim name, or an object type name substring
        needle = str(target_id).strip().lower()
        _ready, zone_id, _lot_id, _zone = self._zone_info()
        for info in self._iter_sims(self._sim_info_manager()):
            if not self._in_zone(info, zone_id):
                continue
            if self._sim_name(info).lower() == needle:
                inst = self._sim_instance(info)
                if inst is not None:
                    return inst
        try:
            manager = self._services().object_manager()
        except Exception:
            manager = None
        if manager is not None:
            for obj in self._all_objects(manager):
                if safe_get(obj, 'sim_info') is not None:
                    continue
                def_name = safe_get(safe_get(obj, 'definition'), 'name')
                hay = (type(obj).__name__ + ' ' + str(def_name or '')).lower()
                if needle in hay:
                    return obj
        raise BridgeError(ErrorCode.TARGET_NOT_FOUND, 'no object or sim named %r on this lot' % (target_id,), 404)

    def push_interaction(self, sim_id, affordance_spec, target_id=None, priority='high', insert='next'):
        if str(priority).lower() not in _PRIORITY_NAMES:
            raise BridgeError(ErrorCode.BAD_REQUEST, 'priority must be one of %s' % (', '.join(_PRIORITY_NAMES),), 400)
        if str(insert).lower() not in _INSERT_NAMES:
            raise BridgeError(ErrorCode.BAD_REQUEST, 'insert must be one of %s' % (', '.join(_INSERT_NAMES),), 400)
        sim_info = self._find_sim(sim_id)
        if sim_info is None:
            raise BridgeError(ErrorCode.SIM_NOT_FOUND,
                              'no sim with id or name %r in the current zone' % (sim_id,), 404)
        sim = self._sim_instance(sim_info)
        if sim is None:
            raise BridgeError(ErrorCode.SIM_NOT_INSTANCED,
                              'sim %s is not instanced on the current lot' % (sim_id,), 409)
        affordance, match = self.resolve_affordance(affordance_spec)
        if target_id in (None, '', 'self', 'me'):
            # No explicit target: pick the nearest object that offers the affordance,
            # falling back to the sim itself for social/self interactions.
            target = self._find_target_for_affordance(affordance, sim) or sim
        else:
            target = self._resolve_target(sim, target_id)
        aff_name = safe_get(affordance, '__name__') or str(affordance)
        reasons = []
        via = None
        ok = False
        try:
            context = self._make_context(sim, target=target, priority=priority, insert=insert)
        except Exception as exc:
            raise BridgeError(ErrorCode.INTERACT_FAILED, 'could not build an InteractionContext: %s: %s'
                              % (type(exc).__name__, exc), 500)
        # 1) sim.push_super_affordance(affordance, target, context)  (verified path)
        try:
            push = getattr(sim, 'push_super_affordance', None)
            if callable(push):
                ok = bool(push(affordance, target, context))
                if ok:
                    via = 'push_super_affordance'
                else:
                    reasons.append('push_super_affordance returned falsy')
            else:
                reasons.append('sim has no push_super_affordance')
        except Exception as exc:
            reasons.append('push_super_affordance raised %s: %s' % (type(exc).__name__, exc))
        # 2) AffordanceObjectPair(...).test / test_and_execute
        if not ok:
            try:
                from interactions.aop import AffordanceObjectPair
                aop = AffordanceObjectPair(affordance, target, affordance, None)
                test = aop.test(context)
                if test:
                    ok = bool(aop.test_and_execute(context))
                    if ok:
                        via = 'aop.test_and_execute'
                    else:
                        reasons.append('aop.test_and_execute returned falsy')
                else:
                    reason = safe_get(test, 'reason') or safe_get(test, 'tooltip') or str(test)
                    reasons.append('aop test failed: %s' % str(reason)[:200])
            except Exception as exc:
                reasons.append('aop path raised %s: %s' % (type(exc).__name__, exc))
        # 3) mixer / sub-interaction enumeration on the target
        if not ok:
            try:
                seen = 0
                potential = target.potential_interactions(context)
                for aop in potential:
                    seen += 1
                    if seen > 400:
                        break
                    if getattr(aop, 'affordance', None) is not affordance:
                        continue
                    try:
                        result = aop.test_and_execute(context)
                    except Exception as exc:
                        reasons.append('mixer execute raised %s: %s' % (type(exc).__name__, exc))
                        continue
                    if result:
                        ok = True
                        via = 'mixer_aop'
                        break
                if not ok and not reasons:
                    reasons.append('affordance not offered by the target right now')
            except Exception as exc:
                reasons.append('mixer enumeration raised %s: %s' % (type(exc).__name__, exc))
        if not ok:
            raise BridgeError(ErrorCode.INTERACT_FAILED,
                              'the game refused %s on the target' % aff_name, 422,
                              {'affordance': aff_name, 'match': match, 'reasons': reasons[:4]})
        target_obj_id = safe_get(target, 'id')
        return {
            'queued': True,
            'affordance': aff_name,
            'affordance_id': to_jsonable(safe_get(affordance, 'guid64')),
            'match': match,
            'target_id': to_jsonable(target_obj_id),
            'via': via,
            'queue': self._queue_items(sim_info),
        }

    def cancel_queue(self, sim_id, interaction_id=None, reason='s4bridge cancel'):
        sim_info = self._find_sim(sim_id)
        if sim_info is None:
            raise BridgeError(ErrorCode.SIM_NOT_FOUND,
                              'no sim with id or name %r in the current zone' % (sim_id,), 404)
        sim = self._sim_instance(sim_info)
        if sim is None:
            raise BridgeError(ErrorCode.SIM_NOT_INSTANCED,
                              'sim %s is not instanced on the current lot' % (sim_id,), 409)
        cancel_type = None
        try:
            from interactions.interaction_finisher import FinishingType
            cancel_type = getattr(FinishingType, 'USER_CANCEL', None)
        except Exception:
            cancel_type = None
        targets = []
        for attr in ('queue', 'si_state'):
            try:
                targets.extend(list(getattr(sim, attr) or []))
            except Exception:
                pass
        seen = set()
        cancelled = []
        for interaction in targets:
            try:
                key = id(interaction)
                if key in seen:
                    continue
                seen.add(key)
                if interaction_id is not None and str(safe_get(interaction, 'id')) != str(interaction_id):
                    continue
                result = False
                cancel_fn = getattr(interaction, 'cancel', None)
                if callable(cancel_fn):
                    try:
                        result = cancel_fn(cancel_type, reason) if cancel_type is not None else cancel_fn(reason)
                    except TypeError:
                        try:
                            result = cancel_fn()
                        except Exception:
                            result = False
                    except Exception:
                        result = False
                if result:
                    cancelled.append(self._interaction_brief(interaction))
            except Exception:
                continue
        if interaction_id is not None and not cancelled:
            raise BridgeError(ErrorCode.INTERACTION_NOT_FOUND,
                              'interaction %r is not running or queued on sim %s' % (interaction_id, sim_id), 404)
        return {'cancelled': cancelled, 'queue': self._queue_items(sim_info)}
