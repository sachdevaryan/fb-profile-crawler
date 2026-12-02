# Facebook GraphQL Field Map

Derived offline from captured `/api/graphql/` responses in `samples/`.
Many Relay responses are **newline-delimited multi-JSON streams**: `obj[0]` carries the primary tree while subsequent objects (`obj[1..N]`) carry deferred fragments identified by `label` and `path` (e.g., `["node", "timeline_list_feed_units", "edges", i, ...]`).

---

## 1. `ProfileCometHeaderQuery`
*(Observed in `0044_ProfileCometHeaderQuery.txt`, 19 JSON objects)*

| Target Field | Verified JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Profile ID | `obj[0].data.user.id` / `obj[0].data.user.profile_header_renderer.user.id` | Numeric string ID |
| Profile name | `obj[0].data.user.profile_header_renderer.user.name` | Also in `header_top_row.profile_user.name` and deferred `obj[1].data.name` |
| Username | `obj[0].data.user.profile_header_renderer.user.username_for_profile` | Optional (`str \| null`) |
| Profile URL | `obj[0].data.user.profile_header_renderer.user.url` | Canonical profile URL |
| Bio | **NOT FOUND** in `ProfileCometHeaderQuery` | Bio is returned in `ProfileCometAboutAppSectionQuery` (`field_type == "bio"`) |
| Follower / Friend counts | `obj[0].data.user.profile_header_renderer.user.profile_social_context.content[].text.text` | Formatted string (e.g., `"1.7K friends"`, `"12K followers"`); raw integer count field not exposed separately |
| Profile photo URL | `obj[0].data.user.profile_header_renderer.user.profilePicLarge.uri` (also `profilePicMedium.uri`, deferred `obj[5..10].data.profile_photo.viewer_image.uri`) | Page link at `profilePhoto.url` |
| Cover photo URL | `obj[0].data.user.profile_header_renderer.user.cover_photo.photo.image.uri` | Photo ID at `cover_photo.photo.id` |
| Pagination (`end_cursor`, `has_next_page`) | **NOT FOUND** | Single-profile header query (not paginated) |

---

## 2. `ProfileCometAboutAppSectionQuery`
*(Observed in `0083`, `0090`, `0091`, `0092`, `0093`, 2 JSON objects each)*

| Target Field | Verified JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Section list | `obj[0].data.user.about_app_sections.nodes[0].activeCollections.nodes[0].style_renderer.profile_field_sections[]` | `style_renderer.__typename == "XFBTimelineAppCollectionDirectoryAboutProfileFieldSectionsRenderer"` |
| Section type & title | `...profile_field_sections[i].field_section_type`, `...profile_field_sections[i].title.text` | Examples observed: `directory_bio` (`"Bio"`), `directory_category` (`"Category"`), `directory_languages` (`"Languages"`), `directory_email` (`"Email"`) |
| About fields | `...profile_field_sections[i].profile_fields.nodes[]` | `__typename == "ProfileField"`; `field_type` (`"bio"`, `"category"`, `"languages"`, `"profile_email"`), `title.text`, `link_url`, `list_item_groups[].list_items[].text.text` |
| Bio | `...profile_field_sections[i].profile_fields.nodes[j].title.text` where `field_type == "bio"` | Found in `0083` (`field_section_type == "directory_bio"`) |
| Sub-tab directory links | `obj[0].data.user.about_app_sections.nodes[0].all_collections.nodes[]` | Contains `name`, `id`, `url` (e.g. `directory_intro`, `directory_contact_info`, `directory_basic_info`) |
| Pagination (`end_cursor`, `has_next_page`) | `obj[1].data.timeline_nav_app_sections.page_info` (`end_cursor`, `has_next_page`) | Nav section cursor in deferred `obj[1]` (`ProfileCometAppSectionFeed_user`) |

---

## 3. `ProfileCometTimelineFeedQuery`
*(Observed in `0045` [2 objs], `0077` [10 objs])*

| Target Field | Verified JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Story node | `obj[0].data.user.timeline_list_feed_units.edges[i].node` | `__typename == "Story"` |
| Post ID | `node.post_id` (also `node.comet_sections.content.story.post_id`); Relay ID at `node.id` | Raw numeric string `post_id` |
| Post text | `node.comet_sections.content.story.message.text` | May be `null` for media-only / shared posts |
| Creation timestamp | `node.creation_time` | Unix epoch seconds (`int`) |
| Permalink | `node.permalink_url` | Canonical post/reel URL |
| Owner ID & name | `node.actors[0].id`, `node.actors[0].name` (also `node.feedback.owning_profile.id`, `.name`) | Inside `Story` and `comet_sections.content.story.actors[]` |
| Image URLs | `Photo` nodes inside `attachments[].styles.attachment.media.photo_image.uri` / `.viewer_image.uri` | Absent when edge has only video or text (`0045`, `0077` had video/shared stories) |
| Video `progressive_url` | `node.attachments[].styles.attachment.media.videoDeliveryResponseFragment.videoDeliveryResponseResult.progressive_urls[].progressive_url` | Also mirrored under `node.comet_sections.content.story.attachments[]` |
| Video duration | `...media.playable_duration_in_ms` | Integer milliseconds (e.g. `30041`) |
| Video view count | **NOT FOUND** in `ProfileCometTimelineFeedQuery` | Not present on timeline feed story `Video` media objects in `0045`/`0077` |
| Reaction count | `...comet_sections.feedback.story.story_ufi_container.story.feedback_context.feedback_target_with_context.comet_ufi_summary_and_actions_renderer.feedback.adaptive_ufi_action_renderers[0].feedback.reaction_count.count` | Also under `...top_reactions.edges[].reaction_count` or nested `reaction_count` dict |
| Comment count | `...feedback_target_with_context.comment_rendering_instance.comments.total_count` | Also inside `adaptive_ufi_action_renderers[1].feedback.comment_rendering_instance.comments.total_count` |
| Share count | `...adaptive_ufi_action_renderers[2].feedback.share_count.count` | Integer `count` |
| Pagination (`end_cursor`, `has_next_page`) | Deferred `obj[N].data.page_info` (where `label` ends in `$page_info` and `path == ["user", "timeline_list_feed_units"]`) | Contains `end_cursor` and `has_next_page` |

---

## 4. `ProfileCometTimelineFeedRefetchQuery`
*(Observed in `0049`, `0052`, `0060`, `0079`, etc., 3–19 JSON objects)*

| Target Field | Verified JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Story node | `obj[0].data.node.timeline_list_feed_units.edges[i].node` AND streamed `obj[k].data.node` (`__typename == "Story"`, `path == ["node", "timeline_list_feed_units", "edges", i]`) | Subsequent feed pages stream individual edges in deferred `obj[k]` |
| Post ID / Text / Timestamp / Permalink / Owner | Same keys as `ProfileCometTimelineFeedQuery` on each `Story` node (`post_id`, `creation_time`, `permalink_url`, `actors[]`, `comet_sections.content.story.message.text`) | Streamed stories may place attachments/feedback in `obj[k].data.node` |
| Image URLs | `attachments[].styles.attachment.media.photo_image.uri` (or `.viewer_image.uri`, `__typename == "Photo"`) | Observed in `0060` inside streamed `obj[2].data.node.attachments[0].styles.attachment.media` |
| Video `progressive_url` & duration | `attachments[].styles.attachment.media.videoDeliveryResponseFragment.videoDeliveryResponseResult.progressive_urls[].progressive_url`, `media.playable_duration_in_ms` | Observed in `0079` |
| Video view count | **NOT FOUND** in `ProfileCometTimelineFeedRefetchQuery` | Absent on timeline story video attachments in `0049`/`0052`/`0060`/`0079` |
| Reaction / Comment / Share counts | Same `feedback_target_with_context` paths as `ProfileCometTimelineFeedQuery` (within `obj[0]` or streamed `obj[k].data.node`) | Observed in `0049`, `0052`, `0079` |
| Pagination (`end_cursor`, `has_next_page`) | Deferred `obj[N].data.page_info` (`path == ["node", "timeline_list_feed_units"]`) | Contains `end_cursor` and `has_next_page` |

---

## 5. `ProfileCometAppCollectionReelsRendererPaginationQuery`
*(Observed in `0010`, `0094`, 36 JSON objects each)*

| Target Field | Verified JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Reel Story node | `obj[0].data.node.aggregated_fb_shorts.edges[i].profile_reel_node.node` | `__typename == "Story"` |
| Reel / Video ID | `...media.id` (also `...node.video.id`) and `...node.post_id` | Raw numeric IDs |
| Caption / Text | `...node.message.text` | String caption |
| Creation timestamp | `...node.creation_time` (also `...media.created_time`) | Unix epoch seconds (`int`) |
| Owner ID & name | `...node.actors[0].id`, `...node.actors[0].name`, and `...media.owner.id` | Author profile ID/name |
| Permalink | `...media.permalink_url` (or `...media.shareable_url` / deferred `FBReelsFeedbackBar_feedback` `data.url`) | e.g., `https://www.facebook.com/reel/<id>/` |
| Video `progressive_url` | `...node.attachments[0].media.videoDeliveryResponseFragment.videoDeliveryResponseResult.progressive_urls[].progressive_url` | Multiple quality variants (`progressive_urls[0]`, `[1]`, etc.) |
| Video duration | `...media.playable_duration_in_ms` (ms) and `...media.length_in_second` (float s) | Both present |
| Video view count | `...media.play_count_reduced` | Formatted string only (e.g., `"236K"`); exact integer `play_count` / `view_count` **NOT FOUND** |
| Reaction count | Deferred `obj[k]` (`label == "...$defer$FBReelsFeedbackBar_feedback"`, matching `path` edge index): `data.fb_reel_react_button.story.feedback.unified_reactors.count` (also `likers.count`) | Integer `count` |
| Comment count | Deferred `obj[k]` (`FBReelsFeedbackBar_feedback` / `FBUnifiedVideoFeedbackBar_feedback`): `data.feedback.total_comment_count` | Integer `total_comment_count` |
| Share count | Deferred `obj[k]` (`FBReelsFeedbackBar_feedback`): `data.feedback.share_count_reduced` | Formatted string only (e.g., `"24K"`); exact integer `share_count` **NOT FOUND** |
| Pagination (`end_cursor`, `has_next_page`) | `obj[0].data.node.aggregated_fb_shorts.page_info` | Contains `end_cursor` and `has_next_page` |

---

## 6. `ProfileCometAppSectionFeedPaginationQuery`
*(Observed in 11 files across `REELS`, `PHOTOS`, `FRIENDS`, `MAP`, `LIVE_VIDEOS`)*

Generic wrapper at `obj[0].data.node.timeline_nav_app_sections.edges[0].node` (`section_type` identifies the active tab).

- **`section_type == "REELS"` (`0085`, 71 JSON objects)**
  - `style_renderer.__typename == "TimelineAppCollectionReelsRenderer"`
  - Collection path: `...all_collections.edges[0].node.style_renderer.collection.aggregated_fb_shorts`
  - Uses the exact same Reel item fields, deferred `FBReelsFeedbackBar_feedback` chunks, and `aggregated_fb_shorts.page_info` structure as `ProfileCometAppCollectionReelsRendererPaginationQuery`.
- **`section_type == "PHOTOS"` (`0086`, 1 JSON object)**
  - `style_renderer.__typename == "TimelineAppCollectionPhotosRenderer"`
  - Photo items: `...style_renderer.collection.pageItems.edges[i].node`
  - Photo ID: `...pageItems.edges[i].node.node.id` (`node.__typename == "Photo"`)
  - Full image URL: `...pageItems.edges[i].node.node.viewer_image.uri` (`width`, `height`)
  - Thumbnail URL: `...pageItems.edges[i].node.image.uri`
  - Accessibility caption: `...pageItems.edges[i].node.node.accessibility_caption`
  - Permalink: `...pageItems.edges[i].node.url`
  - Owner ID: `obj[0].data.node.id` (section owner)
  - Creation timestamp: **NOT FOUND** in Photos grid payload
  - Pagination: `...style_renderer.collection.pageItems.page_info` (`end_cursor`, `has_next_page`); note `...all_collections.edges[0].node.items.page_info` only has `has_next_page`, and `timeline_nav_app_sections.page_info` is for switching tabs.
- **`section_type == "FRIENDS"` / `"MAP"` / `"LIVE_VIDEOS"` (`0012`, `0013`, `0014`, `0087`, `0088`, `0089`, `0096`, `0097`, `0113`)**
  - `FRIENDS` (`url` ends in `/followers`): `...style_renderer.collection.pageItems.edges[].node` lists follower/friend entries (`title.text`, `url`, `image.uri`, `id`) with `pageItems.page_info`.
  - `LIVE_VIDEOS`: empty stub (`0012`/`0087`/`0096`) when profile has no live videos.

---

## 7. `ProfileCometTilesFeedPaginationQuery`
*(Observed in `0047`, `0051`, `0078`, 1 JSON object each)*

| Target Field | Verified JSON Path(s) | Notes |
| :--- | :--- | :--- |
| Tile section node | `obj[0].data.node.profile_tile_sections.edges[i].node` | `__typename == "ProfileTileSection"`; `profile_tile_section_type` (`"EDUCATION"`, `"LINKS"`, `"FRIENDS"`, `"PHOTOS"`) |
| Section title & subtitle | `node.title.text`, `node.subtitle.text` | In `0051`, `FRIENDS` tile has `subtitle.text == "1,786 friends"` |
| Tile items | `node.profile_tile_views.nodes[].view_style_renderer.view.profile_tile_items.nodes[]` | Used by `EDUCATION`, `LINKS`, `FRIENDS`, and `PHOTOS` (`ProfileTileViewPhotoGridRenderer`) |
| Photo tiles (`PHOTOS`) | `profile_tile_items.nodes[j].node` (`__typename == "Photo"`, `.id`, `.viewer_image.uri`), `.image.uri`, `.url` | Same Photo shape as `PHOTOS` section feed |
| About/Intro tiles (`EDUCATION`, `LINKS`) | `profile_tile_items.nodes[j]` (or `.directory_tile_item_renderer.tile_item`) `.item_title.text.text`, `.item_subtitle.text.text`, `.item_title.text.ranges[].entity.url` | Structured intro card entries |
| Pagination (`end_cursor`, `has_next_page`) | `obj[0].data.node.profile_tile_sections.page_info` | Contains `end_cursor` and `has_next_page` |
