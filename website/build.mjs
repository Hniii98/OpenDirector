import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { resolveAtomGitMirror, resolveInstallers, versionOrder, withAtomGitDownloads } from "./installers.mjs";
import { cloudVideoModels, messages } from "./messages.mjs";
import { guides } from "./guides.mjs";

const siteUrl = "https://thinkflowlab.github.io/OpenDirector/";
const repository = "https://github.com/ThinkFlowLab/OpenDirector";
const guidesPath = "guides/";
const pages = {
  "en-US": { path: "en/", hreflang: "en" },
  "zh-CN": { path: "zh-cn/", hreflang: "zh-CN" },
};

function alternateLinks(suffix = "") {
  return [
    ...Object.values(pages).map(({ path, hreflang }) => [hreflang, siteUrl + path + suffix]),
    ["x-default", suffix ? siteUrl + pages["en-US"].path + suffix : siteUrl],
  ].map(([lang, url]) => `<link rel="alternate" hreflang="${lang}" href="${url}">`).join("\n  ");
}

function escapeHtml(value) {
  return value.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

function renderPage(template, values, html) {
  return template.replace(/{{(\w+)}}/g, (_, key) => {
    if (Object.hasOwn(html, key)) return html[key];
    if (Object.hasOwn(values, key)) return escapeHtml(values[key]);
    throw new Error(`Missing website template value ${key}`);
  });
}

const stroke = 'viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"';
const mark = 'viewBox="0 0 24 24" width="24" height="24" fill="currentColor" aria-hidden="true"';
const icons = {
  mac: `<svg ${mark}><path d="M16.9 1c.1 1.4-.5 2.8-1.4 3.8-.9 1-2.2 1.7-3.5 1.6-.1-1.3.5-2.7 1.4-3.7A5.5 5.5 0 0 1 16.9 1ZM20.8 8.5a5.1 5.1 0 0 0 .6 9.1c-.5 1.4-1.1 2.5-2 3.6-1.1 1.5-2 2-3.3 1.9-1.2-.1-2.1-.9-3.7-.9-1.5 0-2.5.8-3.7.9-1.4.1-2.4-.8-3.5-2.3C2 16.4 1.5 10.5 5 7.9a5.4 5.4 0 0 1 5.1-.8c.9.3 1.7.7 2.3.7.8 0 2.5-1.1 4.3-1.1 1.7 0 3.1.6 4.1 1.8Z"/></svg>`,
  windows: `<svg ${mark}><path d="M2 2h9.3v9.3H2zm10.7 0H22v9.3h-9.3zM2 12.7h9.3V22H2zm10.7 0H22V22h-9.3z"/></svg>`,
  assistant: `<svg ${stroke}><rect x="3" y="7" width="18" height="14" rx="5"/><path d="M12 7V3H9M1 12v4m22-4v4M8.5 12v2m7-2v2M10 17h4"/></svg>`,
  docker: `<svg ${mark}><path d="M1 12h15c1.3 0 2-.3 2.7-.9-.8-1.1-.8-2.9-.3-4.1 1.5.8 2.3 2 2.4 3.2 1-.3 2.1-.2 3.2.3-.7 1.6-2 2.4-3.9 2.4C18.4 18.2 14.6 21 8.7 21 3.9 21 1 17.5 1 12Zm1-3h2.7v2.4H2zm3.3 0H8v2.4H5.3zm3.3 0h2.7v2.4H8.6zm3.3 0h2.7v2.4h-2.7zm3.3 0h2.7v2.4h-2.7zM5.3 6H8v2.4H5.3zm3.3 0h2.7v2.4H8.6zm3.3 0h2.7v2.4h-2.7zm0-3h2.7v2.4h-2.7z"/></svg>`,
  python: `<svg ${mark}><path fill="#63b4ea" d="M12 1C7 1 6.6 2.3 6.6 4v2H12v1H4.6C2 7 1 9 1 12s1 5 3.5 5H6v-2a4 4 0 0 1 4-4h4.3a3 3 0 0 0 3-3V4c0-2-1-3-5.3-3ZM9 3a1 1 0 1 1 0 2 1 1 0 1 1 0-2Z" fill-rule="evenodd"/><path fill="#ffdb65" transform="rotate(180 12 12)" fill-rule="evenodd" d="M12 1C7 1 6.6 2.3 6.6 4v2H12v1H4.6C2 7 1 9 1 12s1 5 3.5 5H6v-2a4 4 0 0 1 4-4h4.3a3 3 0 0 0 3-3V4c0-2-1-3-5.3-3ZM9 3a1 1 0 1 1 0 2 1 1 0 1 1 0-2Z"/></svg>`,
  agents: `<svg ${stroke}><path d="M4.5 7l4.5 4.5-4.5 4.5M11.5 16.5h8"/></svg>`,
  sparkle: `<svg ${stroke}><path d="M11 3.5l1.9 5.6 5.6 1.9-5.6 1.9L11 18.5l-1.9-5.6L3.5 11l5.6-1.9z"/><path d="M18.5 15.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/></svg>`,
  film: `<svg ${stroke}><rect x="3.5" y="5" width="17" height="14" rx="2"/><path d="M3.5 9.7h17M3.5 14.3h17M8 5v14M16 5v14"/></svg>`,
  laptop: `<svg ${stroke}><rect x="4.5" y="5" width="15" height="10.5" rx="1.6"/><path d="M2.5 19h19"/></svg>`,
  tv: `<svg ${stroke}><rect x="3" y="6.5" width="18" height="12.5" rx="2.5"/><path d="M8 3.2l3 3.3M16 3.2l-3 3.3M9.5 11.5v3M14.5 11.5v3"/></svg>`,
  github: '<svg viewBox="0 0 16 16" width="20" height="20" fill="currentColor" aria-hidden="true"><path d="M6.766 11.328c-2.063-.25-3.516-1.734-3.516-3.656 0-.781.281-1.625.75-2.188-.203-.515-.172-1.609.063-2.062.625-.078 1.468.25 1.968.703.594-.187 1.219-.281 1.985-.281.765 0 1.39.094 1.953.265.484-.437 1.344-.765 1.969-.687.218.422.25 1.515.046 2.047.5.593.766 1.39.766 2.203 0 1.922-1.453 3.375-3.547 3.64.531.344.89 1.094.89 1.954v1.625c0 .468.391.734.86.547C13.781 14.359 16 11.53 16 8.03 16 3.61 12.406 0 7.984 0 3.563 0 0 3.61 0 8.031a7.88 7.88 0 0 0 5.172 7.422c.422.156.828-.125.828-.547v-1.25c-.219.094-.5.156-.75.156-1.031 0-1.64-.562-2.078-1.609-.172-.422-.36-.672-.719-.719-.187-.015-.25-.093-.25-.187 0-.188.313-.328.625-.328.453 0 .844.281 1.25.86.313.452.64.655 1.031.655s.641-.14 1-.5c.266-.265.47-.5.657-.656"/></svg>',
};

function icon(name) {
  if (!Object.hasOwn(icons, name)) throw new Error(`Unknown website icon ${name}`);
  return `<span class="icon">${icons[name]}</span>`;
}

function renderReel(items) {
  const cells = items.map((item, index) =>
    `<span class="reel-item"><i>${String(index + 1).padStart(2, "0")}</i>${escapeHtml(item)}</span>`).join("");
  return `<div class="reel-set">${cells}</div><div class="reel-set">${cells}</div>`;
}

function renderFeatures(features) {
  return features.map(({ icon: name, frame, alt, title, body }) => `
          <article class="card ${frame ? "shot-step" : "tool-detail"}">
            ${frame ? `<div class="shot-frame frame-${frame}">
              <div role="img" aria-label="${escapeHtml(alt)}"></div>
              <span aria-hidden="true">0${frame}</span>
            </div>` : icon(name)}
            <h3>${escapeHtml(title)}</h3>
            <p>${escapeHtml(body)}</p>
          </article>`).join("");
}

function renderNews({ news, released, releaseNotes }, latest, locale) {
  const chinese = locale === "zh-CN";
  return news.map(({ version, date, iso, body, highlights }) => {
    const published = latest && versionOrder.compare(version, latest.version) <= 0;
    const path = published ? `/tag/${encodeURIComponent(version)}` : "";
    const link = `<a class="version" href="${repository}/releases${path}" aria-label="${escapeHtml(version)} ${escapeHtml(releaseNotes)}">${escapeHtml(version)}</a>`;
    const details = highlights.map(({ emoji, title, text }) => `
                <li><span aria-hidden="true">${escapeHtml(emoji)}</span> <strong>${escapeHtml(title)}${chinese ? "：" : "."}</strong> ${escapeHtml(text)}</li>`).join("");
    return `
          <li>
            <time datetime="${escapeHtml(iso)}">[${escapeHtml(date)}]</time>
            ${escapeHtml(released)} ${link}${chinese ? "，" : " "}<span class="summary">${escapeHtml(body)}</span>
            <ul>${details}</ul>
          </li>`;
  }).join("");
}

function renderDocs(docs) {
  return docs.map(({ title, body, path, lang }) => `
            <li><a href="${repository}/blob/main/${escapeHtml(path)}" hreflang="${escapeHtml(lang)}"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(body)}</span></a></li>`).join("");
}

export function renderDownloadPage(template, installers, locale = "en-US") {
  const copy = messages[locale];
  const page = pages[locale];
  const options = [];
  const notes = new Map();
  for (const [system, format, iconName] of [
    ["mac", "DMG", "mac"],
    ["windows", "EXE", "windows"],
    ["windowsArm64", "EXE", "windows"],
  ]) {
    const name = `${icons[iconName]}<span>${escapeHtml(copy[system])}</span>`;
    const installer = installers[system];
    if (!installer) {
      const unavailable = `<small>${escapeHtml(copy.unavailable)}</small>`;
      options.push(`<li><span>${name}${unavailable}</span></li>`);
      continue;
    }
    const test = installer.test ? ` · ${escapeHtml(copy.testBuild)}` : "";
    const detail = `${escapeHtml(installer.version)} · ${format}${test}`;
    const href = escapeHtml(installer.url);
    options.push(`<li><a data-system="${system}" href="${href}">${name}<small>${detail}</small></a></li>`);
    if (!notes.has(installer.notes)) notes.set(installer.notes, system);
  }

  const releaseNotes = [];
  for (const [url, system] of notes) {
    const key = notes.size === 1 ? "notes" : `${system}Notes`;
    releaseNotes.push(`<a href="${escapeHtml(url)}">${escapeHtml(copy[key])}</a>`);
  }

  const chinese = locale === "zh-CN";
  const latest = Object.values(installers)
    .filter(installer => installer.test !== true)
    .sort((a, b) => versionOrder.compare(b.version, a.version))[0];
  const values = {
    ...copy,
    locale,
    siteRoot: "../",
    englishHref: `../${pages["en-US"].path}`,
    chineseHref: `../${pages["zh-CN"].path}`,
    canonical: siteUrl + page.path,
    ogLocale: locale.replace("-", "_"),
    shareImage: `${siteUrl}canvas.jpg`,
    guidesHref: `./${guidesPath}`,
    dockerHref: `${repository}/blob/main/docs/guides/docker${chinese ? ".zh-CN" : ""}.md`,
    installHref: `${repository}/blob/main/docs/guides/installation${chinese ? ".zh-CN" : ""}.md`,
    aiInstallHref: chinese ? `${repository}/blob/main/README.zh-CN.md#一句话安装` : `${repository}#install-with-ai`,
    dshHref: `${repository}/blob/main/plugins/deepseek-harness/README${chinese ? "" : ".en"}.md`,
    repositoryHref: repository,
    licenseHref: `${repository}/blob/main/LICENSE`,
    releaseHref: latest ? latest.notes : `${repository}/releases`,
    releaseBadge: latest ? `${latest.version} · ${copy.latestRelease}` : "",
  };
  const html = {
    alternates: alternateLinks(),
    guideLinks: Object.entries(guides).map(([slug, guide]) =>
      `<a href="${values.guidesHref}${slug}/">${escapeHtml(guide[locale].link)}</a>`).join(""),
    englishCurrent: chinese ? "" : ' aria-current="page"',
    chineseCurrent: chinese ? ' aria-current="page"' : "",
    sourceOpen: notes.size ? "" : " open",
    primaryHidden: notes.size ? " hidden" : "",
    menuHidden: notes.size ? "" : " hidden",
    releaseBadgeHidden: latest ? "" : " hidden",
    desktopOptions: options.join("\n"),
    desktopNotes: releaseNotes.join("\n    "),
    githubIcon: icons.github,
    assistantIcon: icons.assistant,
    dockerIcon: icons.docker,
    pythonIcon: icons.python,
    tvIcon: icon("tv"),
    headlineHtml: `${escapeHtml(copy.headlineStart)}<em>${escapeHtml(copy.headlineAccent)}</em>${escapeHtml(copy.headlineEnd)}`,
    cloudVideoModels: cloudVideoModels.map(model => `<li>${escapeHtml(model)}</li>`).join(""),
    reel: renderReel(copy.reel),
    features: renderFeatures(copy.features),
    motionPoints: copy.motionPoints.map(point => `<li>${escapeHtml(point)}</li>`).join(""),
    newsItems: renderNews(copy, latest, locale),
    docs: renderDocs(copy.docs),
  };
  return renderPage(template, values, html);
}

function renderGuidePage(template, locale, { suffix, heading, description, shareImage, ogType, content }) {
  const siteRoot = "../".repeat(suffix.split("/").length);
  const chinese = locale === "zh-CN";
  return renderPage(template, {
    ...messages[locale],
    locale,
    siteRoot,
    title: `${heading} | OpenDirector by ThinkFlowLab`,
    description,
    canonical: siteUrl + pages[locale].path + suffix,
    ogLocale: locale.replace("-", "_"),
    shareImage: siteUrl + shareImage,
    ogType,
    homeHref: siteRoot + pages[locale].path,
    englishHref: siteRoot + pages["en-US"].path + suffix,
    chineseHref: siteRoot + pages["zh-CN"].path + suffix,
  }, {
    alternates: alternateLinks(suffix),
    englishCurrent: chinese ? "" : ' aria-current="page"',
    chineseCurrent: chinese ? ' aria-current="page"' : "",
    content,
  });
}

function renderGuideIndex(template, locale) {
  const { navGuides: heading, guidesDescription: description } = messages[locale];
  const links = Object.entries(guides).map(([slug, guide]) => {
    const copy = guide[locale];
    return `<li><a href="./${slug}/"><strong>${escapeHtml(copy.link)}</strong><span>${escapeHtml(copy.description)}</span></a></li>`;
  }).join("");
  return renderGuidePage(template, locale, {
    suffix: guidesPath,
    heading,
    description,
    shareImage: "poster.jpg",
    ogType: "website",
    content: `
      <h1>${escapeHtml(heading)}</h1>
      <p class="guide-lead">${escapeHtml(description)}</p>
      <ul class="doc-list guide-list">${links}</ul>`,
  });
}

function renderGuide(template, slug, guide, locale) {
  const { downloads, allGuides } = messages[locale];
  const copy = guide[locale];
  const media = guide.film ? `
      <figure class="guide-film">
        <video controls playsinline preload="none" width="1280" height="720" poster="../../../film/poster.jpg" src="../../../film/we-can-still-win.mp4" aria-labelledby="film-caption"></video>
        <figcaption id="film-caption">${escapeHtml(copy.videoCaption)}</figcaption>
      </figure>
      <figure class="guide-film">
        <a href="../../../canvas.jpg"><img src="../../../canvas.jpg" width="1280" height="720" loading="lazy" alt="${escapeHtml(copy.imageAlt)}"></a>
      </figure>` : "";
  const sections = copy.sections.map(({ title, paragraphs }) => `
      <section>
        <h2>${escapeHtml(title)}</h2>
        ${paragraphs.map(text => `<p>${escapeHtml(text)}</p>`).join("")}
      </section>`).join("");
  return renderGuidePage(template, locale, {
    suffix: `${guidesPath}${slug}/`,
    heading: copy.heading,
    description: copy.description,
    shareImage: guide.film ? "film/poster.jpg" : "poster.jpg",
    ogType: "article",
    content: `
      <article aria-labelledby="guide-title">
        <header>
          <a class="guide-back" href="../">${escapeHtml(allGuides)}</a>
          <h1 id="guide-title">${escapeHtml(copy.heading)}</h1>
          <p class="guide-lead">${escapeHtml(copy.description)}</p>
        </header>
        ${media}
        ${sections}
        <div class="guide-actions">
          <a class="primary" href="../../#download">${escapeHtml(downloads)}</a>
          <a class="ghost" href="${repository}/blob/main/${escapeHtml(copy.referencePath)}">${escapeHtml(copy.referenceLabel)}</a>
        </div>
      </article>`,
  });
}

if (import.meta.main) {
  const output = process.argv[2];
  const [template, entry, guideTemplate] = await Promise.all(
    ["index.html", "entry.html", "guide.html"].map(name => readFile(new URL(name, import.meta.url), "utf8")),
  );
  const installers = await resolveInstallers();
  const atomgit = resolveAtomGitMirror();
  const paths = [];
  for (const [locale, { path }] of Object.entries(pages)) {
    const pageDirectory = join(output, path);
    await mkdir(pageDirectory, { recursive: true });
    const localized = locale === "zh-CN" && atomgit ? withAtomGitDownloads(installers, atomgit) : installers;
    await writeFile(join(pageDirectory, "index.html"), renderDownloadPage(template, localized, locale));
    const guidesDirectory = join(pageDirectory, guidesPath);
    await mkdir(guidesDirectory, { recursive: true });
    await writeFile(join(guidesDirectory, "index.html"), renderGuideIndex(guideTemplate, locale));
    paths.push(path, path + guidesPath);
    for (const [slug, guide] of Object.entries(guides)) {
      const guideDirectory = join(guidesDirectory, slug);
      await mkdir(guideDirectory, { recursive: true });
      await writeFile(join(guideDirectory, "index.html"), renderGuide(guideTemplate, slug, guide, locale));
      paths.push(`${path}${guidesPath}${slug}/`);
    }
  }
  await writeFile(join(output, "index.html"), renderPage(entry, {
    canonical: siteUrl,
    englishHref: `./${pages["en-US"].path}`,
    chineseHref: `./${pages["zh-CN"].path}`,
    englishLanguage: messages["en-US"].language,
    chineseLanguage: messages["zh-CN"].language,
  }, { alternates: alternateLinks() }));
  const urls = paths.map(path => `  <url><loc>${siteUrl}${path}</loc></url>`);
  await writeFile(join(output, "sitemap.xml"), [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ...urls,
    "</urlset>",
    "",
  ].join("\n"));
}
