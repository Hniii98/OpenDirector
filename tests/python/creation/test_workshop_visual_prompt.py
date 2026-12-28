import json
from types import SimpleNamespace

import pytest
from opendirector.domain.workshop_dialogue import (
    checked_dialogue_timeline,
    dialogue_review_windows,
    intersect_dialogue_timeline,
    observed_visible_speech,
    visual_action,
)
from opendirector.integrations.character_replacement_prompt import compile_prompt
from opendirector.integrations.workshop_prompt_writer import (
    InvalidWorkshopDirections,
    h3_required_times,
    h3_sections,
    rewrite_h3_prompt,
)
from opendirector.integrations.workshop_subtitles import caption_text, check_dialogue
from opendirector.integrations.workshop_visual_prompt import VisualReviewConflict, direct_h3, render_visual
from opendirector.media import character_workshop as media
from PIL import Image

# Workshop visual prompt

# Visual authoring must preserve the workshop's verified H3 instructions.


def source(language='en', *, rules='Keep the door red.', **options):
    mappings = [dict(sourceObjectId='A', label='A', targetImageNumbers=[1], anchors=[dict(inputTime=1)])]
    objects = [dict(sourceObjectId='A', targetCharacterId='target', sourceDescription='Person by the door',
                    targetDescription='Short-haired person', temporalObservations=[],
                    visibilityTransition='Head reappears as the door swings open.')]
    return compile_prompt(objects, mappings, start=0, end=6, seconds=6, h3=True, language=language, scope='head',
                          rules=rules, **options,
                          motion_onsets=[dict(time=4, description='[A] releases the latch.', kind='handoff')],
                          shot_cuts=[dict(time=5, description='[A] hides behind the door.')])


def test_head_edit_covers_hair_beyond_the_neck():
    for language, coverage, reveal, obsolete in [
        ('zh', '垂到颈部、肩背或衣物上的发束', '补全露出的原颈部、衣领和背景', ('脖子以上', '颈部以上', '颈部及以下')),
        ('en', 'strands over the neck, shoulders', 'revealing the original neck, collar and background',
         ('above the neck', 'from the neck down')),
    ]:
        for diffuse in [False, True]:
            prompt = source(language, rules='', diffuse_figures=diffuse)
            assert coverage in prompt and reveal in prompt
            assert not any(term in prompt for term in obsolete)


def writing():
    return dict(traits=['Short hair'], composition='The doorway is in shade.',
                beats=['<Subject 1> is in shadow.', '<Subject 1> lets go.', '<Subject 1> steps behind the door.'])


def test_visual_authoring_preserves_bindings_scope_camera_cuts_sound_and_user_rules():
    for language in ['en', 'zh']:
        draft = source(language)
        hold = 'From 0.50s until 1.30s, <Subject 1> pauses.'
        speech = 'At about 1.40–1.80s, only <Subject 1> speaks.'
        draft = draft.replace('overall_soundscape:', f'{hold}\n{speech}\noverall_soundscape:')
        before = h3_sections(draft)
        prompt = render_visual(draft, 1, writing(), language)
        after = h3_sections(prompt)
        for section in ('retention_analysis', 'overall_soundscape', 'non_diegetic_music'):
            assert before[section] == after[section]
        assert after['subject_definitions'].splitlines()[2:] == before['subject_definitions'].splitlines()[2:]
        assert '<Picture 1>' in after['subject_definitions']
        assert all(line in after['summary'] for line in before['summary'].splitlines())
        assert 'Keep the door red.' in prompt
        assert prompt.count('[Shot 1]') == prompt.count('[Shot 2] At 00:05.000,') == 1
        assert '4.000' in after['detailed_description']
        assert prompt.count(hold) == prompt.count(speech) == 1


def test_reject_unassigned_reference_time_or_speaker():
    for invalid in ['<Picture 2>', '<Subject 7>', '<Subject 2>', 'At 2.5s', 'says hi', '[Shot 3]']:
        proposal = writing()
        proposal['beats'][1] = invalid
        with pytest.raises(InvalidWorkshopDirections):
            render_visual(source(), 1, proposal, 'en')


async def run_writer(responses, trace, *, views=()):
    media = [dict(type='image_url', image_url=dict(url='data:image/jpeg;base64,eA=='))]

    async def reply(request):
        parts = request.messages[0]['content']
        assert parts[1:] == media
        assert ('In a distant full-length shot' in parts[0]['text']) == ('fullBodyScale' in views)
        assert ('Within an extreme facial crop' in parts[0]['text']) == ('closeUpEdits' in views)
        assert ('inside the face (eyes, nose, mouth)' in parts[0]['text']) == ('opticalMatch' in views)
        assert ('Inspect just below each chin' in parts[0]['text']) == ('headBoundary' in views)
        assert ("where that subject's target hair ends" in parts[0]['text']) == ('headBoundary' in views)
        assert ('The very first frame contains an active gesture' in parts[0]['text']) == ('openingGesture' in views)
        assert ('Hold the haze at rest' in parts[0]['text']) == ('persistentDiffusion' in views)
        assert ('Unmarked passers occupy' in parts[0]['text']) == ('foregroundCrossing' in views)
        assert ('dominant BACK view' in parts[0]['text']) == ('sustainedTurnAway' in views)
        assert ('inside the observed row' in parts[0]['text']) == ('crowdLayer' in views)
        if {'sustainedTurnAway', 'crowdLayer'}.intersection(views):
            assert 'This single take follows' not in parts[0]['text']
        body = json.loads(parts[0]['text'].split('Verified input:\n')[1])
        assert body['beatOrder'][1]['required'] == ['<Subject 1>']
        assert 'releases the latch' not in body['draft']
        if 'repair' in body:
            assert body['previous'] and body['repair']
        return json.dumps(next(responses))

    return await direct_h3(source(), 'en', 1, media, reply, 100_000, trace, views=views)


@pytest.mark.anyio
async def test_only_observed_views_receive_special_instructions():
    for views in [{'fullBodyScale', 'opticalMatch'}, {'closeUpEdits'}, {'opticalMatch'},
                                       {'headBoundary', 'opticalMatch'}, {'openingGesture'}, {'foregroundCrossing'},
                                       {'openingGesture', 'foregroundCrossing'}, {'opticalMatch', 'persistentDiffusion'},
                                       {'sustainedTurnAway'}, {'crowdLayer'}, {'sustainedTurnAway', 'crowdLayer',
                                                                              'continuousMotion'}]:
        trace = {}
        await run_writer(iter([writing(), dict(issues=[], conflict=False)]), trace, views=views)
        assert trace['views'] == sorted(views)


@pytest.mark.anyio
async def test_review_corrects_only_affected_field_and_rechecks_fixed_facts():
    await check_review_corrects_only_affected_field_and_rechecks_fixed_facts()
    await check_review_must_not_silently_reverse_a_binding()


async def check_review_corrects_only_affected_field_and_rechecks_fixed_facts():
    trace = {}
    review = dict(issues=['Arm is hidden.'], conflict=False, edits={'beats.1': '<Subject 1> drops the hidden latch.'})
    prompt = await run_writer(iter([writing(), review]), trace)
    assert 'drops the hidden latch' in prompt and 'lets go' not in prompt
    assert trace['outcome'] == 'corrected' and trace['attempts'] == trace['reviews'] == 1
    assert trace['fields'] == ['beats.1']


@pytest.mark.anyio
async def test_failed_repair_does_not_discard_actor_or_replace_picture():
    trace = {}
    invalid = dict(issues=['Bad edit'], conflict=False, edits={'beats.1': '<Subject 9> releases it.'})
    missing = dict(issues=['Missing motion.'], conflict=False)
    prompt = await run_writer(iter([writing(), invalid, writing(), missing, writing(),
                                   dict(issues=[], conflict=False)]), trace)
    assert '<Subject 9>' not in prompt and trace['outcome'] == 'accepted'
    assert trace['attempts'] == 3 and trace['reviews'] == 3


async def check_review_must_not_silently_reverse_a_binding():
    with pytest.raises(VisualReviewConflict):
        await run_writer(iter([writing(), dict(conflict=True, issues=['Track conflict'])]), {})


@pytest.mark.anyio
async def test_writer_is_bounded_and_never_uses_unchecked_prose():
    invalid = writing()
    invalid['beats'].pop()
    trace = {}
    with pytest.raises(InvalidWorkshopDirections):
        await run_writer(iter([invalid] * 3), trace)
    assert trace['attempts'] == 3 and trace['reviews'] == 0


def test_two_people_with_one_card_keep_both_source_tracks_and_the_same_time():
    objects, mappings = [], []
    for index, label in enumerate(('A', 'B')):
        mappings.append(dict(sourceObjectId=label, label=label, targetImageNumbers=[1], anchors=[dict(inputTime=1)]))
        objects.append(dict(sourceObjectId=label, targetCharacterId='shared', sourceDescription=label,
                            targetDescription='Short hair', temporalObservations=[
                                dict(time=2, description=('Waves.', 'Looks down.')[index])]))
    draft = compile_prompt(objects, mappings, start=0, end=4, seconds=4, h3=True)
    proposal = writing()
    proposal['beats'][1:] = ['<Subject 1> on <Subject 2> waves.', '<Subject 1> on <Subject 3> looks down.']
    assert render_visual(draft, 1, proposal, 'en').count('At 2.000s') == 2
    proposal['beats'][2] = '<Subject 1> on <Subject 2> looks down.'
    with pytest.raises(InvalidWorkshopDirections, match='Subject 3'):
        render_visual(draft, 1, proposal, 'en')


def test_visual_evidence_uses_one_sheet_and_mark_per_person_within_image_limit(monkeypatch):
    from opendirector.application.character_workshop import CharacterWorkshop, media

    monkeypatch.setattr(media, 'facts', lambda clip: {})
    monkeypatch.setattr(media, 'timestamped_frame_sheet', lambda clip, info: (b'jpeg', [0, 1.2]))
    parts = [dict(type='video_url', video_url=dict(url='mp4'))]
    for label in ('Marked source person A, anchor 1', 'Marked source person A, anchor 2',
                  'Marked source person B, anchor 1', 'Target appearance reference picture 1.'):
        parts.extend((dict(type='text', text=label), dict(type='image_url', image_url=dict(url=label))))
    result = CharacterWorkshop.visual_evidence(None, parts, 4)
    assert len(result) == 8 and '1.200' in result[0]['text']
    assert [item['text'] for item in result[2::2]] == [
        'Target appearance reference picture 1.', 'Marked source person A, anchor 1',
        'Marked source person B, anchor 1']
    assert CharacterWorkshop.visual_evidence(None, parts, 1) == []


def test_defocus_is_scoped_to_verified_soft_head_edits():
    for zh in [True, False]:
        from opendirector.integrations.workshop_visual_prompt import _diffuse_scale

        views = {'headBoundary', 'opticalMatch', 'persistentDiffusion'}
        for flag in views:
            assert not _diffuse_scale(views - {flag}, zh)
        close = _diffuse_scale(views, zh)
        full = _diffuse_scale(views | {'fullBodyScale'}, zh)
        assert close and full.endswith(close) and len(full) > len(close)


def test_diffuse_full_figure_requires_consistent_evidence_across_tracks():
    from opendirector.application.character_workshop import diffuse_full_figure

    confirmed = dict(diffuseFullFigure=True, persistentDiffusion=True)
    wide = dict(fullBodyScale=['Distant figure'])
    soft = dict(opticalMatch=['Diffusion at rest'])
    both = wide | soft
    assert diffuse_full_figure(confirmed, [both, both])
    for tracks in ([], [wide, soft], [both, soft], [both, wide], [both, dict(both, closeUpEdits=['Profile'])]):
        assert not diffuse_full_figure(confirmed, tracks)
    for key in confirmed:
        assert not diffuse_full_figure({**confirmed, key: 'true'}, [both])


@pytest.mark.anyio
async def test_diffuse_figures_keep_identity_at_first_cut_and_preserve_locked_fields():
    for language in ['zh', 'en']:
        await check_diffuse_figures_keep_identity_at_first_cut_and_preserve_locked_fields(language)


async def check_diffuse_figures_keep_identity_at_first_cut_and_preserve_locked_fields(language):
    from opendirector.integrations.character_replacement_prompt import LIP_MOTION_INSTRUCTIONS, preview_instruction

    assert source(language, diffuse_figures=True) == source(language)
    preview = dict(picture=2, time=1.5)
    draft = source(language, rules='', preview=preview, diffuse_figures=True)
    before = h3_sections(draft)
    views = {'headBoundary', 'fullBodyScale', 'opticalMatch', 'persistentDiffusion', 'diffuseFullFigure'}
    proposal = writing()
    proposal['beats'][2] = '<Subject 1> steps into view.'
    corrected = '<Subject 1> has short hair and glasses as soft as the collar.'
    replies = iter((proposal, dict(issues=['Restore eyewear'], conflict=False, edits={'beats.2': corrected})))

    async def reply(request):
        text = request.messages[0]['content'][0]['text']
        assert 'where the heads FIRST appear' in text and 'Soft outlines alone' in text
        assert 'in the composition by its' not in text
        return json.dumps(next(replies))

    trace = {}
    prompt = await direct_h3(draft, language, 1, [], reply, 100_000, trace, views=views)
    after = h3_sections(prompt)
    assert trace['outcome'] == 'corrected'
    assert after['summary'].splitlines() == [before['summary'].splitlines()[0], proposal['composition'],
                                            before['summary'].splitlines()[-1]]
    assert '[Shot 2] At 00:05.000, ' + corrected in prompt and '4.000' in prompt
    assert 'Person by the door' in prompt and LIP_MOTION_INSTRUCTIONS[language] in prompt
    assert preview_instruction(preview, language).strip() in prompt
    assert after['retention_analysis'] == before['retention_analysis']


def test_collar_opening_is_visual_but_speech_stays_locked():
    from opendirector.integrations.workshop_visual_prompt import InvalidWorkshopDirections, _prose

    phrase = '下颌在领口开口上方收窄，尖领开口处可见颈部。'
    assert _prose(phrase, set()) == phrase
    with pytest.raises(InvalidWorkshopDirections):
        _prose(phrase + '他随后开口。', set())


def test_motion_detail_uses_source_frames_and_never_displaces_reference_cards(monkeypatch):
    from opendirector.application.character_workshop import CharacterWorkshop, media

    times = [i / 25 for i in range(100)]
    monkeypatch.setattr(media, 'facts', lambda clip: {'times': times})
    monkeypatch.setattr(media, 'timestamped_frame_sheet', lambda clip, info: (b'overview', [0, 1.2]))
    calls = []

    def render(clip, timestamps, indices, *layout):
        calls.append(indices)
        return [(b'details', [timestamps[i] for i in indices])]

    monkeypatch.setattr(media, 'render_frame_sheets', render)
    parts = [dict(type='text', text='Target appearance reference picture 1.'),
             dict(type='image_url', image_url=dict(url='card'))]
    events = [{'time': t} for t in (0, 1.2, 1.201, 2.76)]
    views = {'openingGesture', 'foregroundCrossing'}
    base = CharacterWorkshop.visual_evidence(None, parts, 3, events=events)
    assert CharacterWorkshop.visual_evidence(None, parts, 2, motion_views=views, events=events) == base
    assert not calls
    extra = CharacterWorkshop.visual_evidence(None, parts, 3, motion_views=views, events=events)
    assert extra[:-2] == base and extra[-2]['text'].endswith('0.000, 0.160, 0.400, 1.200, 2.760')
    assert calls == [[0, 4, 10, 30, 69]]
    for view in ('foregroundCrossing', 'sustainedTurnAway', 'crowdLayer'):
        CharacterWorkshop.visual_evidence(None, parts, 3, motion_views={view}, events=events)
    assert calls[1:] == [[0, 30, 69]] * 3


def test_compact_single_track_preserves_clocks_and_yields_to_cuts_scope_and_rules():
    for language in ['zh', 'en']:
        check_compact_single_track_preserves_clocks_and_yields_to_cuts_scope_and_rules(language)


def check_compact_single_track_preserves_clocks_and_yields_to_cuts_scope_and_rules(language):
    mappings = [dict(sourceObjectId='A', label='A', targetImageNumbers=[1], anchors=[dict(inputTime=1)])]
    objects = [dict(sourceObjectId='A', targetCharacterId='target', sourceDescription='Person in row two',
                    targetDescription='Loose waves', temporalObservations=[])]

    def draft(**options):
        return compile_prompt(objects, mappings, start=0, end=6, seconds=6, language=language, h3=True,
                              scene_milestones=[dict(time=2, description='[A] faces away.')], **options)

    compact = draft(compact_track=True)
    assert len(compact) < len(draft())
    proposal = dict(traits=['Loose waves'], composition='Back view.',
                    beats=['<Subject 1> turns.', '<Subject 1> faces away.'])
    prompt = render_visual(compact, 1, proposal, language, views={'sustainedTurnAway'})
    details = h3_sections(prompt)['detailed_description']
    assert details.startswith('[Shot 1]') and details.count('[Shot 1]') == 1
    assert h3_sections(compact)['detailed_description'].split('[Shot 1]')[0].strip() in details
    assert '2.000' in prompt and '<Picture 1>' in prompt
    assert ('保留其余人原貌' if language == 'zh' else 'Leave all others unchanged') in prompt
    for guard in (dict(rules='Keep the scarf.'), dict(scope='head'), dict(scope='face'),
                  dict(shot_cuts=[dict(time=3, description='[A] reappears.')])):
        assert draft(compact_track=True, **guard) == draft(**guard)


def test_whole_person_silhouette_edit_survives_without_repeating_view_notes():
    for views in [set(), {'crowdLayer'}]:
        for language in ['zh', 'en']:
            mappings = [dict(sourceObjectId='A', label='A', targetImageNumbers=[1], anchors=[dict(inputTime=1)])]
            change = 'Replace the high ponytail with loose waves.'
            objects = [dict(sourceObjectId='A', targetCharacterId='target', sourceDescription='Person on the left',
                            targetDescription='Loose waves', temporalObservations=[], appearanceEdits=change,
                            opticalMatch=['Soft as the collar.'])]
            draft = compile_prompt(objects, mappings, start=0, end=6, seconds=6, language=language, h3=True)
            proposal = dict(traits=['Loose waves'], composition='Soft as the collar.', beats=['<Subject 1> turns.'])
            prompt = render_visual(draft, 1, proposal, language, appearance=(change,), views=views)
            assert prompt.count(change) == prompt.count('Soft as the collar.') == 1


@pytest.mark.anyio
async def test_oversize_request_never_reaches_harness():
    async def unexpected(request):
        pytest.fail('The request was too large.')

    with pytest.raises(InvalidWorkshopDirections):
        await direct_h3(source(), 'en', 1, [], unexpected, 5, {})


@pytest.mark.anyio
async def test_harness_writes_and_reviews_the_same_frames_without_editing_immutable_facts():
    for conflict in [False, True]:
        await check_harness_writes_and_reviews_the_same_frames_without_editing_immutable_facts(conflict)


async def check_harness_writes_and_reviews_the_same_frames_without_editing_immutable_facts(conflict):
    from opendirector.application.character_workshop import CharacterWorkshop
    from opendirector.domain.projects import ProjectError

    calls = []
    parts = [dict(type='image_url', image_url=dict(url='data:image/jpeg;base64,eA=='))]

    async def reply(runtime, model, thinking, messages):
        assert runtime == 'codex' and model == 'test-model'
        body = messages[-1]['content']
        assert body[1:] == parts
        calls.append(body[0]['text'])
        if len(calls) == 1:
            return json.dumps(writing())
        return json.dumps(dict(issues=['Fixed track contradiction'] if conflict else [], conflict=conflict))

    service = CharacterWorkshop(None, None, cli_rewrite=reply)
    row = SimpleNamespace(analysisHarness=SimpleNamespace(runtime='codex', runtimeModel='test-model',
                                                         thinking='auto'), promptLanguage='en', id='test')
    payload = dict(draft=source(), trace={}, views=set(), canFallback=True, targetCount=1)
    if conflict:
        with pytest.raises(ProjectError) as error:
            await service.write_prompt_directions(row, 'h3', payload, parts)
        assert error.value.code == 'workshop_analysis'
    else:
        result = await service.write_prompt_directions(row, 'h3', payload, parts)
        assert 'lets go' in result and payload['trace']['outcome'] == 'accepted'
    assert len(calls) == 2 and 'h3-review' in calls[1]


# Workshop dialogue

def test_visible_speech_requires_observed_endpoints_and_consecutive_evidence():
    check_visible_speech_requires_observed_endpoints_and_consecutive_evidence()
    check_visible_speech_cannot_join_frames_from_separate_candidate_excerpts()


def check_visible_speech_requires_observed_endpoints_and_consecutive_evidence():
    frames = [7.083, 7.250, 7.417, 7.583, 7.792]
    people = [dict(label='C', sourceLabels=['A', 'C'], sourceObjectId='man')]
    observed = dict(startSeconds=frames[0], endSeconds=frames[-1], sourceLabel='[A]', frameTimes=frames)
    turns = observed_visible_speech([
        observed, dict(observed, sourceLabel='C'),
        dict(observed, startSeconds=6.133, endSeconds=7.86),
        dict(observed, frameTimes=[7.083, 7.400, 7.792]),
        dict(observed, frameTimes=[7.083, 7.250, 7.792]),
        dict(observed, sourceLabel='unmapped'),
    ], people, frames)
    assert len(turns) == 1
    assert turns[0]['frameTimes'] == frames
    assert turns[0]['sourceLabel'] == 'C'
    assert intersect_dialogue_timeline([(2.68, 13.04)], turns) == [
        dict(start=2.68, end=13.04, status='preserve_source', sourceLabel=None, sourceObjectId=None)]


def test_speaker_sheets_sample_only_original_candidate_ranges_within_the_image_budget(monkeypatch):
    times = [i / 24 for i in range(24 * 14)]
    candidates = [(0.6, 1.3), (2.68, 13.04), (13.16, 14.0)]

    def render(clip, timestamps, indices, width, height, page_size, columns):
        return [(b'frame sheet', tuple(timestamps[i] for i in indices[n:n + page_size]))
                for n in range(0, len(indices), page_size)]

    monkeypatch.setattr(media, 'render_frame_sheets', render)
    pages = media.timestamped_candidate_frames(None, {'times': times}, candidates, 2)
    assert len(pages) == 2
    grouped = [[], [], []]
    for _, page, groups in pages:
        for frame, group in zip(page, groups, strict=True):
            grouped[group - 1].append(frame)
    for picked, (start, end) in zip(grouped, candidates, strict=True):
        assert 3 <= len(picked) and sorted(set(picked)) == picked
        assert start <= picked[0] < start + 1/24
        assert end - 1/24 <= picked[-1] < end
    assert sum(map(len, grouped)) == 32


def check_visible_speech_cannot_join_frames_from_separate_candidate_excerpts():
    frames = [.1, .2, .3, .6, .7, .8]
    turns = [dict(startSeconds=.1, endSeconds=.8, frameTimes=frames, sourceLabel='A'),
             dict(startSeconds=.6, endSeconds=.8, frameTimes=frames[-3:], sourceLabel='A')]
    results = observed_visible_speech(turns, [dict(label='A', sourceObjectId='a')], frames,
                                      candidates=[(.08, .35), (.58, .85)])
    assert [turn['start'] for turn in results] == [.6]


def test_visible_speech_overlap_uses_the_audio_bounds_only_for_a_short_majority():
    for audio, visible, expected in [
        ((10.7, 11.5), (10.65, 11.3), (10.7, 11.5)),
        ((2.68, 13.04), (7.208, 8.333), None),
        ((2.68, 13.04), (7.0, 8.5), None),
        ((2.68, 13.04), (7.0, 8.501), (7.0, 8.501)),
        ((3, 5), (3.25, 4.751), (3.25, 4.751)),
        ((3, 5), (3.25, 4.75), (3, 5)),
        ((3, 4.5), (3.25, 4.25), (3, 4.5)),
        ((3, 5), (3, 4), None),
        ((3, 4), (3, 3.5), None),
        ((3, 4), (3, 3.501), (3, 4)),
        ((3, 4), (2, 3.2), None),
        ((3, 4), (4, 5), None),
    ]:
        start, end = visible
        cue, = intersect_dialogue_timeline([audio], [dict(start=start, end=end, sourceLabel='B', sourceObjectId='woman')])
        assert (cue['start'], cue['end']) == (expected if expected is not None else audio)
        assert cue['status'] == ('onscreen' if expected is not None else 'preserve_source')
        assert cue['sourceObjectId'] == ('woman' if expected is not None else None)


def test_visible_speech_does_not_add_interrupted_turns_or_assign_two_speakers_to_one_time():
    check_visible_speech_does_not_add_interrupted_turns_or_assign_two_speakers_to_one_time()
    check_dialogue_evidence_keeps_music_and_offscreen_speech_off_the_visible_cast()


def check_visible_speech_does_not_add_interrupted_turns_or_assign_two_speakers_to_one_time():
    def turn(start, end, label):
        return dict(start=start, end=end, sourceLabel=label, sourceObjectId=label)

    assert intersect_dialogue_timeline([(0, 5)], [turn(0, .6, 'A'), turn(2, 2.6, 'A')])[0]['status'] == 'preserve_source'
    assert intersect_dialogue_timeline([(0, 5)], [turn(0, 1.6, 'A'), turn(1, 1.5, 'B')])[0]['status'] == 'preserve_source'
    assert [cue['sourceLabel'] for cue in intersect_dialogue_timeline(
        [(0, 5)], [turn(0, 1.6, 'A'), turn(2, 3.6, 'B')])] == ['A', 'B']


def check_dialogue_evidence_keeps_music_and_offscreen_speech_off_the_visible_cast():
    windows = dialogue_review_windows([(2.68, 13.04)])
    assert len(windows) == 6
    assert windows[0]['start'] == 2.68 and windows[-1]['end'] == 13.04
    assert all(w['end'] - w['start'] <= 2 for w in windows)
    assert all(w['needsAudioConfirmation'] for w in windows)
    samples = {w['windowId']: [round(w['start'] + offset, 3)
                               for offset in (.15, .45, .75, 1.05, 1.35)] for w in windows}
    mappings = [dict(label='A', sourceObjectId='man'), dict(label='B', sourceObjectId='woman')]
    assignments = [
        dict(windowId=1, sourceLabel='A', visualEvidence='speaking', frameTimes=samples[1][:1]),
        dict(windowId=2, sourceLabel='A', visualEvidence='speaking', frameTimes=samples[2], audioEvidence='no_dialogue'),
        dict(windowId=3, visualEvidence='quiet', frameTimes=samples[3], audioEvidence='speech'),
        dict(windowId=4, visualEvidence='quiet', frameTimes=samples[4], audioEvidence='speech', offscreenEvidence='narration'),
        dict(windowId=5, sourceLabel='B', visualEvidence='speaking', frameTimes=samples[5], audioEvidence='speech'),
    ]
    timeline = checked_dialogue_timeline(windows, assignments, mappings, samples, heard_audio=True)
    assert [item['status'] for item in timeline] == [
        'uncertain', 'uncertain', 'speech_unassigned', 'offscreen', 'onscreen', 'uncertain']
    assert [item['sourceObjectId'] for item in timeline] == [None, None, None, None, 'woman', None]
    visual_only = checked_dialogue_timeline(windows, assignments, mappings, samples)
    assert visual_only[3]['status'] == 'quiet_on_screen'
    assert visual_only[4]['status'] == 'uncertain'
    short = dialogue_review_windows([(10.70, 11.50)])
    matching = [10.8, 11, 11.2, 11.4]
    female = dict(windowId=1, sourceLabel='[B]', visualEvidence='speaking', frameTimes=matching)
    assert checked_dialogue_timeline(short, [female], mappings, {1: matching})[0]['sourceObjectId'] == 'woman'
    assert visual_action('[A]看向右侧，随后张嘴说话，[B]从他身后向左走。') == '[A]看向右侧，[B]从他身后向左走'


@pytest.mark.anyio
async def test_h3_writer_cannot_add_a_speaker_to_a_quiet_window():
    quiet = 'From 2.68s until 4.41s, keep the original quiet expressions.'
    draft = '\n'.join((
        'subject_definitions: <Subject 1> is the actor.',
        'summary: Replace <Subject 1> in place.',
        'retention_analysis: Preserve the original camera.',
        'detailed_description:', quiet,
        'overall_soundscape: Preserve the original audio.',
        'non_diegetic_music: Keep the existing score.',
    ))
    attempts = []

    async def complete(request):
        attempts.append(request.messages[0]['content'][0]['text'])
        if len(attempts) == 1:
            return draft.replace(quiet, quiet + '\n<Subject 1> starts speaking.')
        return draft

    result = await rewrite_h3_prompt(None, draft, 'en', '', (), 100_000, complete=complete, checked_dialogue=True)
    assert result == draft
    assert len(attempts) == 2
    assert 'Keep speech actions only in the supplied verified lines' in attempts[1]


# Workshop subtitles

# Subtitle evidence can fill a line, never choose a speaker or clock.


LIMITS = dict(maxImages=6, imageBytes=200000, requestBytes=500000)
PEOPLE = [dict(label='A', sourceObjectId='one', targetImageNumbers=[1], anchors=[dict(inputTime=0)])]


def turn(start, end):
    return dict(start=start, end=end, sourceLabel='A', sourceObjectId='one')


def test_reject_unreliable_captions():
    for pair in [
        None, [], ['abc'], ['yes', 'no'], [1, 1], ['', ''], ['<Subject 2>'] * 2, ['x\nsummary:'] * 2,
        ['我曾发誓我要忘记她去爱一个活在眼前的人'] * 2, ['A: Hello'] * 2,
    ]:
        assert caption_text(pair, .8) is None


@pytest.mark.anyio
async def test_read_captions_only_after_visual_verification(monkeypatch):
    monkeypatch.setattr(media, 'facts', lambda _: {})
    def strips(clip, info, windows):
        assert windows == [(0, .8), (2, 3), (4, 5)]
        return [Image.new('RGB', (160, 60)) for _ in windows]
    monkeypatch.setattr(media, 'subtitle_strips', strips)

    async def complete(request):
        assert sum(x['type'] == 'image_url' for x in request.messages[0]['content']) == 3
        return json.dumps({'1': ['我也不在意'] * 2, '2': ['hello'] * 2, '3': ['hello'] * 2})

    turns = [turn(.1, .75), turn(2, 3), turn(4, 5)]
    same, cues = await check_dialogue(None, [(0, .8), (1, 1.4), (2, 3), (4, 5)], turns, PEOPLE, complete, LIMITS)
    assert same == turns and cues[1]['status'] == 'preserve_source'
    assert cues[0]['subtitle'] == dict(language='Chinese', text='我也不在意')
    assert all('subtitle' not in c for c in cues[1:])
    for lang in ['zh', 'en']:
        objects = [dict(sourceObjectId='one', targetCharacterId='new', sourceDescription='At left',
                        targetDescription='Short hair', temporalObservations=[])]
        prompt = compile_prompt(objects, PEOPLE, start=0, end=6, seconds=6, h3=True, dialogue=cues,
                                language=lang, motion_onsets=[dict(time=.2, description='[A] moves.',
                                                                   holdStart=0, hold='Long still pose')])
        facts = h3_required_times(h3_sections(prompt)['detailed_description'])
        assert sum('<Subject 1> (S1)' in line and '<d>[Chinese] 我也不在意' in line for line in facts) == 1
        assert 'Long still pose' not in prompt and '0.200' in prompt


@pytest.mark.anyio
async def test_doubtful_mouth_motion_checked_before_reading_text():
    for long in [True, False]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            await check_doubtful_mouth_motion_checked_before_reading_text(monkeypatch, long)


async def check_doubtful_mouth_motion_checked_before_reading_text(monkeypatch, long):
    monkeypatch.setattr(media, 'facts', lambda _: {'times': [i / 10 for i in range(110)]})
    monkeypatch.setattr(media, 'render_frame_sheets', lambda clip, times, indices, *_:
                        [(b'pixels', [times[i] for i in indices])])
    monkeypatch.setattr(media, 'subtitle_strips', lambda *_: [Image.new('RGB', (160, 60))])

    async def complete(request):
        if 'Transcribe' in request.messages[0]['content'][0]['text']:
            assert not long
            return 'invalid JSON'
        return json.dumps(dict(visibleSpeech=[] if long else [
            dict(sourceLabel='A', startSeconds=.1, endSeconds=.9, frameTimes=[.1, .4, .7, .9])]))

    turns, cues = await check_dialogue(None, [(0, 10 if long else 1)],
                                      [turn(2, 5) if long else turn(.2, .5)], PEOPLE, complete, LIMITS)
    if long:
        assert turns == [] and cues[0]['status'] == 'preserve_source'
    else:
        assert turns[0]['start'] == .1 and cues[0]['status'] == 'onscreen'
        assert 'subtitle' not in cues[0]


def test_subtitle_regions_sample_two_distinct_frames_inside_each_turn(monkeypatch):
    def decode(*args, **kwargs):
        graph = args[args.index('-vf') + 1]
        assert "select='eq(n,2)+eq(n,5)'" in graph
        return bytes(20 * 4 * 3) + bytes([255]) * (20 * 4 * 3)
    monkeypatch.setattr(media, 'ffmpeg', decode)
    info = dict(width=20, height=20, times=[i / 10 for i in range(10)])
    band, = media.subtitle_strips(None, info, [(.1, .7)])
    assert band.getpixel((0, 0)) == (0, 0, 0)
    assert band.getpixel((0, 7)) == (255, 255, 255)


def test_captioned_turns_keep_the_other_person_silent_across_a_cut():
    for language, listener in [
        ('en', 'keep <Subject {}> silent whenever visible'),
        ('zh', '若 <Subject {}> 在画面中可见，保持原片的无声听者反应'),
    ]:
        people = [*PEOPLE, dict(label='B', sourceObjectId='two', targetImageNumbers=[2], anchors=[dict(inputTime=0)])]
        objects = [dict(sourceObjectId=p['sourceObjectId'], targetCharacterId=p['label'],
                        sourceDescription=side, targetDescription=hair)
                   for p, side, hair in zip(people, ['left', 'right'], ['black hair', 'grey hair'], strict=True)]
        turns = [dict(start=i, end=i+1, sourceObjectId=p['sourceObjectId'], status='onscreen',
                      subtitle=dict(language='English', text=text))
                 for i, (p, text) in enumerate(zip(people, ['Good night.', 'See you.'], strict=True))]
        prompt = compile_prompt(objects, people, start=0, end=2, seconds=2, h3=True, scope='head', language=language,
                                dialogue=turns, shot_cuts=[dict(time=1, description='[B] in close-up, [A] off screen.')])
        facts = h3_required_times(h3_sections(prompt)['detailed_description'])
        first, cut, second = facts
        assert '<Subject 2> in close-up, <Subject 1> off screen.' in cut
        for number, line, cue in zip([1, 2], [first, second], turns, strict=True):
            assert f'<Subject {number}> (S{number})' in line
            assert listener.format(3-number) in line and listener.format(number) not in line
            assert line.endswith('<d>[English] ' + cue['subtitle']['text'])
        assert prompt.count('<d>') == 2


def test_numpy_vad_fallback_platform_gate_and_speech_discrimination(monkeypatch, caplog):
    import asyncio, builtins, logging, subprocess, sys, types
    import numpy as np
    from opendirector.application.character_workshop import CharacterWorkshop
    from opendirector.media import workshop_dialogue

    real_import, sr = builtins.__import__, 16000
    pcm16 = lambda x: np.clip(x * 32767.0, -32768, 32767).astype('<i2')

    def hide_vad(exc_cls=ModuleNotFoundError):
        monkeypatch.setattr(builtins, '__import__', lambda n, *a, **k: (_ for _ in ()).throw(exc_cls('no webrtcvad')) if n == 'webrtcvad' else real_import(n, *a, **k))

    def speech(sec, peak=0.18):
        n, t = int(sr * sec), np.arange(int(sr * sec), dtype=np.float32) / sr
        f0, f1, f2 = 135.0 + 25.0 * np.sin(2 * np.pi * 2.3 * t), 520.0 + 240.0 * np.sin(2 * np.pi * 3.1 * t), 1550.0 + 480.0 * np.cos(2 * np.pi * 2.4 * t)
        phase = 2 * np.pi * np.cumsum(f0) / sr
        out = sum((np.exp(-0.5 * ((k * f0 - f1) / 140.0) ** 2) + 0.7 * np.exp(-0.5 * ((k * f0 - f2) / 220.0) ** 2) + 0.15 / k) * np.sin(k * phase) for k in range(1, 20))
        syl = 0.35 + 0.65 * np.abs(np.sin(np.pi * 3.5 * t))
        sig = out * syl + np.random.default_rng(7).normal(0.0, 0.08, n).astype(np.float32) * (syl < 0.55)
        return pcm16(sig / (np.max(np.abs(sig)) + 1e-12) * peak)

    def detect(samples, duration):
        monkeypatch.setattr(workshop_dialogue.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=samples.tobytes(), stderr=b''))
        return workshop_dialogue.speech_intervals('clip.mp4', duration)

    hide_vad(ModuleNotFoundError)
    for plat_sys, plat_cfg in (('win32', 'win-amd64'), ('linux', 'linux-x86_64'), ('darwin', 'macosx-15.0-arm64')):
        monkeypatch.setattr(workshop_dialogue.sys, 'platform', plat_sys)
        monkeypatch.setattr(workshop_dialogue.sysconfig, 'get_platform', lambda p=plat_cfg: p)
        with pytest.raises(ModuleNotFoundError):
            detect(speech(0.8), 0.8)

    monkeypatch.setattr(workshop_dialogue.sys, 'platform', 'win32')
    monkeypatch.setattr(workshop_dialogue.sysconfig, 'get_platform', lambda: 'win-amd64')
    svc = object.__new__(CharacterWorkshop)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(svc.audio_speech_intervals(types.SimpleNamespace(id='run-x64'), 'clip.mp4', 0.8)) == []
    assert 'workshop.dialogue_detection_failed' in caplog.text

    monkeypatch.setattr(builtins, '__import__', real_import)
    fake_vad = types.SimpleNamespace(Vad=lambda mode: types.SimpleNamespace(is_speech=lambda frame, rate: mode == 3 and rate == sr))
    monkeypatch.setitem(sys.modules, 'webrtcvad', fake_vad)
    assert detect(speech(0.6), 0.6) == [(0.0, 0.6)]

    monkeypatch.setattr(workshop_dialogue.sysconfig, 'get_platform', lambda: 'win-arm64')
    hide_vad(ImportError)
    with pytest.raises(ImportError):
        detect(speech(0.6), 0.6)

    hide_vad(ModuleNotFoundError)
    for peak in (0.18, 0.018):
        cont = detect(speech(1.2, peak), 1.2)
        assert len(cont) == 1 and cont[0][0] <= 0.04 and cont[0][1] >= 1.14
    pad = pcm16(np.random.default_rng(42).normal(0.0, 0.001, int(sr * 0.4)))
    paused = np.concatenate([pad, speech(0.5, 0.16), pad, speech(0.5, 0.018), pad])
    monkeypatch.setattr(workshop_dialogue.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=paused.tobytes(), stderr=b''))
    intervals = asyncio.run(svc.audio_speech_intervals(types.SimpleNamespace(id='run-arm64'), 'clip.mp4', 2.2))
    assert len(intervals) == 2 and len(dialogue_review_windows(intervals)) == 2

    t, rng = np.arange(sr * 2, dtype=np.float32) / sr, np.random.default_rng(42)
    for signal in (
        pcm16(0.15 * np.sin(2 * np.pi * 440 * t)), pcm16(0.018 * np.sin(2 * np.pi * 440 * t)),
        pcm16(0.15 * np.sin(2 * np.pi * 700 * t)), pcm16(0.10 * np.sin(2 * np.pi * 60 * t)),
        pcm16(0.05 * sum(np.sin(2 * np.pi * f * t) for f in (261.6, 329.6, 392.0)) + rng.normal(0.0, 0.003, len(t))),
        pcm16(0.03 * sum(np.sin(2 * np.pi * f * t) for f in (220, 440, 660, 880, 1100)) + rng.normal(0.0, 0.003, len(t))),
        pcm16(rng.normal(0.0, 0.05, len(t))), np.zeros(len(t), dtype='<i2'),
    ):
        assert detect(signal, 2.0) == []
