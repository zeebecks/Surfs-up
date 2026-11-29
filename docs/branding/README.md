# SurfsUP logo

An original Lake Michigan silhouette with a curling wave, generated with the built-in ImageGen tool. No reference images or previous logo assets were used.

- `surfsup-logo-source.png`: unmodified 1254 × 1254 transparent source.
- `../../app/static/surfsup-logo.png`: 112 × 240 transparent header export, with excess canvas padding cropped.
- `../../app/static/surfsup-favicon.png`: 128 × 128 transparent browser icon.

Exports use macOS `sips` to crop canvas padding and resize, preserving alpha. The source is retained for future exports.

## Home screen icons

- `../../app/static/apple-touch-icon.png`: 180 × 180 Apple Touch Icon.
- `../../app/static/android-chrome-192x192.png`: 192 × 192 Android/PWA icon.
- `../../app/static/android-chrome-512x512.png`: 512 × 512 Android/PWA icon.

These exports use the original high-resolution source, crop its transparent margins,
and center the complete logo on an opaque sRGB `#101c23` background matching the
site. macOS CoreGraphics/ImageIO handles compositing and PNG export. The logo
occupies 80% of the Apple icon's height and 72% of the Android icons' height,
keeping the Android artwork inside the central 80%-diameter maskable safe circle.
Corners are left square so each operating system can apply its own icon shape.

The shared `app/templates/base.html` links the Apple icon and
`app/static/site.webmanifest` on every page. The manifest sets both names to
`SurfsUP`, uses `/` for the app identity, launch URL, and navigation scope, and
requests standalone display with `#101c23` theme and launch background colors.
The implementation follows [Apple's home screen metadata guidance](https://developer.apple.com/library/archive/documentation/AppleApplications/Reference/SafariWebContent/ConfiguringWebApplications/ConfiguringWebApplications.html)
and [Google's manifest guidance](https://web.dev/articles/add-manifest).

After deploying over HTTPS, verify a fresh installation from both the home page
and a spot page: use Safari's **Share → Add to Home Screen** on iOS and Chrome's
**Add to Home screen / Install app** on Android. Confirm the logo, `SurfsUP` name,
standalone launch, and navigation among the site's pages. Remove an existing
home screen shortcut and add it again when checking the updated icon. These
settings configure installation presentation; the app still requires a network
connection for live conditions.

## Final generation prompt

Use case: logo-brand. Create one original standalone symbol for SurfsUP, a Lake Michigan surf conditions website. No lettering or words. An artistic, clean, compact emblem whose outer silhouette is recognizably Lake Michigan: long north-south lake, broad organic northern basin with a subtle Green Bay inlet on its northwest, narrowing toward a softly rounded southern end. Integrate ONE expressive curling surf-wave cutout into the lower interior of the lake shape, without destroying the lake outline. A tasteful hand-cut print / modern outdoor-brand aesthetic, bold simplified shapes with a little organic character, crisp edges. Muted seafoam mint #99dfcc and warm off-white #eef1e9 with a restrained deeper teal accent. Designed to sit beside a wordmark on a deep slate #101c23 website header and remain readable at 56px and as a favicon. Center one large mark with modest padding on a genuinely transparent background, square canvas. No badge frame, no glow, no circuits, no photography, no mockup, no flags, no three parallel wavy strokes. This is a wholly new design; do not reuse any previous images.
