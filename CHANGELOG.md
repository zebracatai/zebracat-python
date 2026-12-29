# Changelog

## 0.3.0 (unreleased)

### Added
- Regenerated from the live OpenAPI document (161 operations, was 157). New methods:
  - `price_video`: about what a video costs, before you plan one.
  - `update_post`: change the caption and hashtags of a scheduled post.
  - `use_own_song`: use your own song for a music video.
  - `reset_api_keys`: new values for every API key (dashboard login only).
- New fields: `song` on `generate_music`, and the workflow settings `remake_sources`, `remake_sort`, `remake_rules`,
  `remake_tags`, `remake_channels`, `own_accounts` and `variations_per_winner`.

### Fixed
- The README links to the page where API keys are made.

## 0.2.0 (2026-12-08)

### Added
- Regenerated from the live OpenAPI document (157 operations, was 104). 53 new methods, among them:
  - **Media tools:** `create_image`, `create_clip`, `reframe_video`, `upscale_media`, `remove_background`,
    `add_captions`, `transcribe_media`, `remove_filler_words`, `lipsync_video`, `create_avatar_video`,
    `list_reactions`, `create_reaction_video`, `create_clips`, `generate_music`, `generate_sound_effect`,
    `score_virality`, `list_media_models`, `get_media`.
  - **Video:** `edit_video`, `get_video_edits`, `get_video_virality`, `plan_ad_variants`, `get_ad_variants`.
  - **Library:** glossaries (`list_glossaries`, `create_glossary`, `get_glossary`, `update_glossary`,
    `delete_glossary`), `design_voice` and `save_designed_voice`, avatar looks (`list_avatar_looks`,
    `create_avatar_look`, `set_avatar_look`, `delete_avatar_look`).
  - **Workflows:** `list_workflows`, `create_workflow`, `get_workflow`, `update_workflow`, `delete_workflow`,
    `pause_workflow`, `resume_workflow`, `run_workflow`, `list_workflow_runs`, `add_workflow_input`,
    `change_workflow_next_video`, `plan_videos`, `decide_workflow_plan`, `list_workflow_drafts`,
    `act_on_workflow_draft`, `approve_workflow_drafts`, `set_workflow_auto_approve`, `list_upcoming_videos`.
- Every paid call (a `402` in its answers) sends an `Idempotency-Key`, as before.

## 0.1.0 (2026-11-21)

- First release: generated from the public OpenAPI (104 operations), with auth, retries, idempotency keys,
  typed errors and `wait_for_video`.
