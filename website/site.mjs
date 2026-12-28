import { messages } from "./messages.mjs";
import "./language.mjs";

const copy = messages[document.documentElement.lang];

const heroActions = document.querySelector(".hero .actions");
const installers = new Map([...heroActions.querySelectorAll("a[data-system]")].map(link => [link.dataset.system, link]));

const header = document.querySelector(".top");
const scrollActions = header.querySelector(".scroll-actions");
const headerActions = heroActions.cloneNode(true);
scrollActions.appendChild(headerActions);
const downloadControls = [heroActions, headerActions].map((actions) => ({
  recommended: actions.querySelector("a.primary"),
  summary: actions.querySelector("summary"),
  compact: actions === headerActions,
}));

async function detectPlatform() {
  const { userAgentData, userAgent } = navigator;
  if (userAgentData?.mobile || /Android|iPhone|iPad|iPod/i.test(userAgent)
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)) return {};
  const platform = userAgentData?.platform || navigator.platform;
  const family = /^mac/i.test(platform) ? "mac" : /^win/i.test(platform) ? "windows" : null;
  if (!family || !userAgentData?.getHighEntropyValues) return { system: family };

  try {
    const { architecture, bitness, wow64 } = await userAgentData.getHighEntropyValues([
      "architecture", "bitness", "wow64",
    ]);
    if (!architecture || !bitness) return { system: family };
    if (family === "mac") {
      return { system: "mac", compatible: architecture === "arm" && bitness === "64" };
    }
    if (architecture === "arm" && bitness === "64") {
      return { system: "windowsArm64", compatible: true };
    }
    return { system: "windows", compatible: architecture === "x86" && (bitness === "64" || wow64 === true) };
  } catch {
    return { system: family };
  }
}

function updateDownloadButtons(platform) {
  const installer = platform.compatible && installers.get(platform.system);
  let menuLabel = copy.downloads;
  if (installer) menuLabel = copy.all;
  else if (platform.system === "mac" && platform.compatible === undefined && installers.has("mac")) menuLabel = copy.chooseMac;

  for (const { recommended, summary, compact } of downloadControls) {
    if (!installers.size) {
      recommended.href = "#install-heading";
      recommended.textContent = compact ? copy.shortInstall : copy.source;
      recommended.setAttribute("aria-label", copy.source);
      continue;
    }
    recommended.hidden = !installer;
    if (installer) {
      recommended.href = installer.href;
      const label = copy[`${platform.system}Download`];
      recommended.textContent = compact ? copy.shortDownload : label;
      if (!compact) {
        const text = document.createElement("span");
        text.textContent = label;
        text.append(installer.querySelector("small").cloneNode(true));
        recommended.replaceChildren(installer.querySelector("svg").cloneNode(true), text);
      }
      recommended.setAttribute("aria-label", label);
    } else {
      recommended.removeAttribute("href");
    }
    summary.querySelector("span").textContent = compact && !installer ? copy.shortDownload : menuLabel;
    summary.setAttribute("aria-label", menuLabel);
  }
}

const menus = [...document.querySelectorAll(".install-choices details, .scroll-actions details")];
function closeOutsideMenus(event) {
  for (const downloads of menus) {
    if (downloads.open && !downloads.contains(event.target)) downloads.open = false;
  }
}
document.addEventListener("pointerdown", closeOutsideMenus);
document.addEventListener("focusin", closeOutsideMenus);
for (const downloads of menus) {
  downloads.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !downloads.open) return;
    downloads.open = false;
    downloads.querySelector("summary").focus();
  });
}

const film = document.querySelector(".film-player video");
const shots = [...document.querySelectorAll(".film-shot")];
const stage = document.querySelector(".canvas-stage");
const canvasShots = document.querySelector(".canvas-shots");
const timeline = document.querySelector(".canvas-timeline");
const outputStill = document.querySelector(".canvas-output img");
const outputClip = document.querySelector(".canvas-output video");
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

if (!reducedMotion.matches && "IntersectionObserver" in window) {
  document.documentElement.classList.add("reveal");
  const revealObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add("is-visible");
      revealObserver.unobserve(entry.target);
    }
  }, { rootMargin: "0px 0px -10% 0px" });
  for (const item of document.querySelectorAll("[data-reveal]")) revealObserver.observe(item);
  reducedMotion.addEventListener("change", () => document.documentElement.classList.remove("reveal"));
}

const guideLink = document.querySelector(".guide-link");
const guideImage = guideLink?.querySelector(".guide-preview");
function placeGuideImage() {
  const { top, bottom } = guideLink.getBoundingClientRect();
  const above = top - 66;
  const below = window.innerHeight - bottom - 10;
  guideImage.classList.toggle("is-below", above < guideImage.offsetHeight && below > above);
}
guideLink?.addEventListener("pointerenter", placeGuideImage);
guideLink?.addEventListener("focus", placeGuideImage);

let stageVisible = false;
let demoPhase = "idle";
let demoTimer;
let selectedShot = null;

function markTimeline(index) {
  timeline.style.setProperty("--shot-index", index);
  timeline.toggleAttribute("data-active", true);
}

function showFilmShot(index) {
  if (selectedShot === index) return;
  selectedShot = index;
  clearTimeout(demoTimer);
  outputClip.pause();
  outputClip.hidden = true;
  shots.forEach((shot, i) => {
    shot.setAttribute("aria-pressed", String(i === index));
    canvasShots.children[i].setAttribute("aria-current", String(i === index));
  });
  markTimeline(index);
  outputStill.src = shots[index].querySelector("img").src;
  outputStill.hidden = false;
}

for (const [index, shot] of shots.entries()) {
  const link = document.createElement("a");
  link.href = "#film";
  link.setAttribute("aria-label", shot.querySelector(".shot-caption span").textContent);
  canvasShots.append(link);

  function playShot(event) {
    showFilmShot(index);
    film.currentTime = Number(shot.dataset.at);
    const trigger = event.currentTarget;
    film.play().catch((error) => {
      if (error.name !== "AbortError" && document.activeElement === trigger) film.focus();
    });
  }
  shot.addEventListener("click", playShot);
  link.addEventListener("click", playShot);
}

function syncFilmShot() {
  const index = shots.findLastIndex((shot) => Number(shot.dataset.at) <= film.currentTime);
  if (index >= 0) showFilmShot(index);
}
film.addEventListener("play", syncFilmShot);
film.addEventListener("seeking", syncFilmShot);
film.addEventListener("timeupdate", () => { if (selectedShot !== null) syncFilmShot(); });
// WebKit leaves a failed playback request in the playing state.
film.addEventListener("error", () => film.pause());

const officeShot = shots.findIndex((shot) => shot.dataset.at === "20");
function runCanvasDemo() {
  clearTimeout(demoTimer);
  if (selectedShot !== null || reducedMotion.matches || !stageVisible || document.hidden) {
    outputClip.pause();
    return;
  }
  if (demoPhase === "idle") {
    canvasShots.children[officeShot].setAttribute("aria-current", "true");
    demoPhase = "selected";
  }
  if (demoPhase === "selected") {
    demoTimer = setTimeout(() => {
      markTimeline(officeShot);
      demoPhase = "timeline";
      runCanvasDemo();
    }, 500);
  } else if (demoPhase === "timeline") {
    demoTimer = setTimeout(() => {
      outputClip.poster = shots[officeShot].querySelector("img").src;
      outputClip.src = new URL("./film/office-preview.mp4", import.meta.url).href;
      outputClip.hidden = false;
      demoPhase = "preview";
      runCanvasDemo();
    }, 480);
  } else if (demoPhase === "preview" && !outputClip.ended && outputClip.paused) {
    outputClip.play().catch((error) => {
      // An interrupted preview can resume. Other failures leave its poster on screen.
      if (error.name !== "AbortError") demoPhase = "poster";
    });
  }
}
new IntersectionObserver(([entry]) => {
  stageVisible = entry.intersectionRatio >= .55;
  runCanvasDemo();
}, { threshold: .55 }).observe(stage);
document.addEventListener("visibilitychange", runCanvasDemo);
reducedMotion.addEventListener("change", runCanvasDemo);

for (const button of document.querySelectorAll("[data-copy]")) {
  const code = button.parentElement.querySelector("code");
  const label = button.querySelector("small") ?? button;
  const originalLabel = label.textContent;
  button.hidden = false;
  let reset;
  button.addEventListener("click", async () => {
    clearTimeout(reset);
    try {
      await navigator.clipboard.writeText(code.textContent);
      label.textContent = copy.copied;
    } catch {
      const preview = code.closest("details");
      if (preview) preview.open = true;
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      label.textContent = copy.copyManual;
    }
    reset = setTimeout(() => { label.textContent = originalLabel; }, 1800);
  });
}

const languageGroup = header.querySelector(".languages");
function updateHeader() {
  const compact = window.scrollY > 80;
  if (compact === header.classList.contains("is-scrolled")) return;
  header.classList.toggle("is-scrolled", compact);
  const outgoing = compact ? languageGroup : scrollActions;
  if (outgoing.contains(document.activeElement)) header.querySelector(".brand").focus({ preventScroll: true });
  languageGroup.inert = compact;
  scrollActions.inert = !compact;
  if (!compact) headerActions.querySelector("details").open = false;
}
window.addEventListener("scroll", updateHeader, { passive: true });
updateHeader();

updateDownloadButtons({});
updateDownloadButtons(await detectPlatform());
