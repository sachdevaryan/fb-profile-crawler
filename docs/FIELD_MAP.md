# Facebook GraphQL & SSR Field Map

Derived offline from captured `/api/graphql/` responses and SSR `<script type="application/json">` HTML blobs in `samples/`.
All sample IDs, names, URLs, and pagination tokens below are replaced with `<PLACEHOLDER>` values.
Many Relay responses are **newline-delimited multi-JSON streams**: `obj[0]` holds the primary tree while deferred objects (`obj[1..N]`) carry fragments tagged with `label` and `path`.

---

## 1. Profile Header & Metadata

### A. `ProfileCometHeaderQuery`
*(Observed in personal-profile header sample and public-Page `page_0023_ProfileCometHeaderQuery.txt`, 19 JSON objects)*

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| `name` | `obj[0].data.user.profile_header_renderer.user.name` (also `...header_top_row.profile_user.name`, `obj[1].data.name`) | `"<PROFILE_NAME>"` |
| `bio` | `obj[0].data.user.profile_header_renderer.user.header_top_row.profile_user.profile_status.profile_status_text.text` | Present on public Page / Creator profiles (`page_0023` & `newprofile` SSR); **NOT FOUND** on personal profile header (`0044`) |
| `follower count` | `obj[0].data.user.profile_header_renderer.user.profile_social_context.content[0].text.text` | Formatted string (e.g. `"<N>K followers"`) on Page/Creator profiles (`page_0023`); **NOT FOUND** on personal profile header (`0044`) |
| `friend count` | `obj[0].data.user.profile_header_renderer.user.profile_social_context.content[0].text.text` | Formatted string (e.g. `"<N>K friends"`) on personal profile (`0044`); **NOT FOUND** on Page (`page_0023`, which shows followers + following) |
| `category` | **NOT FOUND** in `ProfileCometHeaderQuery` | Found on Page timeline query (`page_0013`: `obj[0].data.user.delegate_page.category_name`) and in `About` (`directory_category`) |
| `profile photo URL` | `obj[0].data.user.profile_header_renderer.user.profilePicLarge.uri` (fallback `profilePicMedium.uri`, `obj[5..10].data.profile_photo.viewer_image.uri`) | Page link at `profilePhoto.url` (`https://www.facebook.com/photo/?fbid=<PHOTO_ID>&set=<SET_ID>`) |
| `cover photo URL` | `obj[0].data.user.profile_header_renderer.user.cover_photo.photo.image.uri` | Photo ID at `...cover_photo.photo.id` |
| `id` / `url` / `username` | `obj[0].data.user.id`, `...profile_header_renderer.user.url`, `...username_for_profile` | `username_for_profile` may be `null`; vanity slug appears in `url` (`https://www.facebook.com/<PROFILE_SLUG>`) |
| `intro items` | `obj[0].data.user.profile_header_renderer.user.profile_intro_card.context_items.edges[].node` | Present on personal profile (`0044`); carries `profile_field_type`, `short_title.text`, `page_uri` |
| `pagination` | **NOT FOUND** | Single-profile header query |

### B. SSR HTML Blobs (`<script type="application/json">`)
*(Observed in `newprofile_0001_...html` and `videourl_0001_...html`)*

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Header user (`name`, `bio`, `follower count`, `profile photo URL`, `cover photo URL`) | `blob[55].require[0][3][0].__bbox.require[13][3][1].__bbox.result.data.user.profile_header_renderer.user.*` | Identical schema to `ProfileCometHeaderQuery` embedded directly in initial HTML on `profile.php?id=<USER_ID>&sk=reels_tab` |
| Standalone video/reel `owner` (`id`, `name`, `url`) | `blob[69]...actors[0]` (`id`, `name`, `url`) | Present in `videourl_0001_...html`; resolves standalone `/reel/<VIDEO_ID>` to author profile URL |

---

## 2. `ProfileCometAboutAppSectionQuery`
*(Observed in personal/creator `0083`–`0093` and Page `page_0029_ProfileCometAboutAppSectionQuery.txt`, 2 JSON objects each)*

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Section container | `obj[0].data.user.about_app_sections.nodes[0].activeCollections.nodes[0].style_renderer.profile_field_sections[]` | `style_renderer.__typename == "XFBTimelineAppCollectionDirectoryAboutProfileFieldSectionsRenderer"` |
| `bio` | `...profile_field_sections[i].profile_fields.nodes[j].title.text` (and `.renderer.field.text_content.text`) where `field_type == "bio"` | Observed in both `0083` and `page_0029` (`field_section_type == "directory_bio"`) |
| `category` | `...profile_field_sections[i].profile_fields.nodes[j].title.text` where `field_type == "category"` | Observed in `0090` (`directory_category`); **NOT FOUND** in `page_0029` (which returned the `Bio` sub-tab only; Page category appeared in `page_0013`) |
| Other About fields (`Languages`, `Email`, etc.) | `...profile_field_sections[i].field_section_type`, `...title.text`, `...profile_fields.nodes[j].{field_type, title.text, link_url, list_item_groups[].list_items[].text.text}` | Each About sub-tab click fires a separate `ProfileCometAboutAppSectionQuery` |
| Sub-tab directory links | `obj[0].data.user.about_app_sections.nodes[0].all_collections.nodes[]` | Contains `name`, `id`, `url` (`https://www.facebook.com/<PROFILE_SLUG>/directory_<TAB>`) |
| `pagination` | `obj[1].data.timeline_nav_app_sections.page_info.{end_cursor, has_next_page}` | Deferred nav-section cursor in `obj[1]` |

---

## 3. Reels & Video Containers

### A. `ProfileCometAppCollectionReelsRendererPaginationQuery` & `ProfileCometAppSectionFeedPaginationQuery` (`section_type == "REELS"`)
*(Observed in `0010`, `0085`, `page_0041`–`page_0047`, `newprofile_0011`–`0014`, `videourl_0034`)*

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Reel Story node | `obj[0].data.node.aggregated_fb_shorts.edges[i].profile_reel_node.node` (or `...style_renderer.collection.aggregated_fb_shorts.edges[i]...` in `AppSectionFeed`) | `__typename == "Story"` |
| `id` / `post_id` / `permalink` | `...media.id`, `...node.post_id`, `...media.permalink_url` | `https://www.facebook.com/reel/<VIDEO_ID>/` |
| `reel duration` | `...attachments[0].media.playable_duration_in_ms` (`int` ms) & `...length_in_second` (`float` s) | Both present |
| `play count` | `...attachments[0].media.play_count_reduced` | Formatted string only (e.g. `"<N>K"`); exact integer `play_count` / `view_count` **NOT FOUND** |
| `thumbnail` | `...attachments[0].media.preferred_thumbnail.image.uri` & `...thumbnailImage.uri` | Direct image CDN URL (`<CDN_URL>`) |
| `progressive_url` | `...attachments[0].media.videoDeliveryResponseFragment.videoDeliveryResponseResult.progressive_urls[].progressive_url` | Multiple quality variants (`[0]`, `[1]`, etc.) |
| `reaction breakdown` | **NOT FOUND** | Only `supported_reaction_infos` (static metadata) and aggregate `unified_reactors.count` / `likers.count` in deferred `obj[k]` (`label == "...$defer$FBReelsFeedbackBar_feedback"`, `data.fb_reel_react_button.story.feedback.{unified_reactors, likers}.count`) |
| `comment count` | Deferred `obj[k]` (`FBReelsFeedbackBar_feedback` / `FBUnifiedVideoFeedbackBar_feedback`): `data.feedback.total_comment_count` | Exact integer |
| `share count` | Deferred `obj[k]` (`FBReelsFeedbackBar_feedback`): `data.feedback.share_count_reduced` | Formatted string (e.g. `"<N>"` or `"<N>K"`); exact integer `share_count` **NOT FOUND** |
| `video owner id/name/url` | `...node.actors[0].{id, name, url}` and `...attachments[0].media.owner.{__typename, id}` (and in deferred `obj[k]` footer/logging chunks) | Author ID, display name, and canonical profile URL |
| `creation_time` / `text` | `...node.creation_time`, `...node.message.text` | Unix epoch seconds (`int`), caption text |
| `pagination` | `obj[0].data.node.aggregated_fb_shorts.page_info.{end_cursor, has_next_page}` | Ignore nested `stars_send_payments.page_info` in deferred objects |

### B. `FBUnifiedVideoContainerQuery` (`videourl_0011`, `0018`) & `FBUnifiedVideoRootWithEntrypointQuery` (`newprofile_0024`, `0026`)
*(Observed when opening a standalone reel/video URL or clicking a reel into the unified video player)*

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Primary video node | `FBUnifiedVideoRootWithEntrypointQuery`: `obj[0].data.video.creation_story.attachments[0].media` · `FBUnifiedVideoContainerQuery`: streamed `obj[k].data.node.attachments[0].media` (`path == ["viewer", "video_feed_unit_feed", "edges", i]`) | `media.__typename == "Video"` |
| `reel duration` | `...media.playable_duration_in_ms`, `...media.length_in_second` | Present |
| `play count` | **NOT FOUND** | Neither `play_count` nor `play_count_reduced` appears in `FBUnifiedVideoContainerQuery` or `FBUnifiedVideoRootWithEntrypointQuery` |
| `thumbnail` | `...media.first_frame_thumbnail`, `...media.preferred_thumbnail.image.uri` | Direct `<CDN_URL>` |
| `progressive_url` | `...media.videoDeliveryResponseFragment.videoDeliveryResponseResult.progressive_urls[].progressive_url` | Present |
| `reaction breakdown` | **NOT FOUND** | Aggregate only in deferred `FBUnifiedVideoFeedbackBar_feedback`: `data.fb_reel_react_button.story.feedback.{unified_reactors, likers}.count` |
| `comment count` | Deferred `FBUnifiedVideoFeedbackBar_feedback`: `data.feedback.total_comment_count` | Exact integer |
| `share count` | Deferred `FBUnifiedVideoFeedbackBar_feedback`: `data.feedback.share_count_reduced` | Formatted string; exact integer `share_count` **NOT FOUND** |
| `video owner id/name/url` | `FBUnifiedVideoRoot`: deferred `obj[2].data.actors[0].{id, name, url}` & `obj[2].data.attachments[0].media.owner.{id, name, url}` · `FBUnifiedVideoContainer`: deferred `obj[4].data.actors[0].{id, name, url}` & `obj[4].data.attachments[0].media.owner.{id, name, url}` | Full `id`, `name`, and profile `url` (`https://www.facebook.com/profile.php?id=<USER_ID>` or `<PROFILE_SLUG>`) |
| `creation_time` | Deferred footer `obj[2]` / `obj[4]`: `data.creation_time` | Unix epoch seconds |
| `pagination` | `FBUnifiedVideoContainerQuery`: deferred `obj[k].data.page_info.{end_cursor, has_next_page}` | **NOT FOUND** in `FBUnifiedVideoRootWithEntrypointQuery` |

---

## 4. Timeline Posts (`ProfileCometTimelineFeedQuery` & `ProfileCometTimelineFeedRefetchQuery`)
*(Observed in `0045`–`0082`, `page_0013`–`0020`, `newprofile_0019`–`0023`)*

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| `category` (Page header context) | `obj[0].data.user.delegate_page.category_name` (alongside `delegate_page.best_description.text`) | Observed in `page_0013_ProfileCometTimelineFeedQuery.txt` |
| `post id` / `creation_time` / `permalink` | `Story` node: `post_id`, `creation_time`, `permalink_url` | Primary feed at `timeline_list_feed_units.edges[].node` and streamed `obj[k].data.node` |
| `post text` | `...comet_sections.content.story.message.text` | Excludes nested `attached_story` |
| `shared_post` | `...attached_story` subtrees: `post_id`/`id`, `actors[0].name`, `message.text`, `permalink_url`/`wwwURL` | Preserved in `Post.shared_post` |
| `image URLs` | `Photo` nodes inside `attachments[].styles.attachment.media.{photo_image, viewer_image}.uri` | Observed in `0060` (`obj[2].data.node...`) |
| `video URLs` & `duration` | `Video` nodes: `...videoDeliveryResponseResult.progressive_urls[].progressive_url`, `playable_duration_in_ms` | `play_count` **NOT FOUND** on timeline story videos |
| `reaction count` | `...comet_ufi_summary_and_actions_renderer.feedback.adaptive_ufi_action_renderers[0].feedback.reaction_count.count` | Exact integer |
| `reaction breakdown` | `...comet_ufi_summary_and_actions_renderer.feedback.top_reactions.edges[].{node.localized_name, reaction_count, i18n_reaction_count}` | Observed in `page_0013` & `0079` (e.g. `"Like"`, `"Love"`, `"Sad"`) |
| `comment count` | `...feedback_target_with_context.comment_rendering_instance.comments.total_count` | Exact integer |
| `share count` | `...adaptive_ufi_action_renderers[2].feedback.share_count.count` | Exact integer |
| `owner id/name` | `Story.actors[0].{id, name}` / `feedback.owning_profile.{id, name}` | Excludes nested `attached_story` |
| `pagination` | Deferred `obj[N].data.page_info.{end_cursor, has_next_page}` (`path` ends in `timeline_list_feed_units`) | Cursor for feed pagination |

---

## 5. Photos & Profile Tiles (`ProfileCometAppSectionFeedPaginationQuery` & `ProfileCometTilesFeedPaginationQuery`)

| Target Field | Exact JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Photo item (`PHOTOS` section) | `...style_renderer.collection.pageItems.edges[i].node` (`node.__typename == "Photo"`, `.id`, `.viewer_image.{uri, width, height}`, `.accessibility_caption`, wrapper `.image.uri`, `.url`) | `created_at` **NOT FOUND** in grid payload; pagination at `pageItems.page_info` |
| Intro / Photo tiles | `obj[0].data.node.profile_tile_sections.edges[i].node` (`__typename == "ProfileTileSection"`, `profile_tile_section_type`, `profile_tile_views.nodes[].view_style_renderer.view.profile_tile_items.nodes[]`) | Covers `EDUCATION`, `LINKS` (`item_title.text.text`), `FRIENDS` (`subtitle.text`), `PHOTOS` (`ProfileTileViewPhotoGridRenderer`); pagination at `profile_tile_sections.page_info` |
