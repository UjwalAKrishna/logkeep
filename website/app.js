import { createPlayer } from "./terminal-player.js?v=1";

const COPIED_MS = 2000;
const TILT_DEG = 3;
const MAGNET_PX = 6;

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const finePointer = matchMedia("(hover: hover) and (pointer: fine)");

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.className = "offscreen";
  document.body.append(area);
  area.select();
  const copied = document.execCommand("copy");
  area.remove();
  if (!copied) throw new Error("copy command failed");
}

function setUpCopyButtons() {
  const status = document.querySelector("#copy-status");
  for (const button of document.querySelectorAll("button[data-copy]")) {
    const source = document.getElementById(button.dataset.copy);
    let timer = 0;
    button.hidden = false;
    button.addEventListener("click", async () => {
      let message = "Copied";
      try {
        await copyText(source.textContent);
      } catch {
        message = "Press Ctrl+C";
        window.getSelection().selectAllChildren(source);
      }
      button.textContent = message;
      status.textContent = message === "Copied" ? "Copied to the clipboard" : "Text selected, press Ctrl+C";
      clearTimeout(timer);
      timer = setTimeout(() => {
        button.textContent = "Copy";
        status.textContent = "";
      }, COPIED_MS);
    });
  }
}

async function setUpTerminal() {
  const container = document.querySelector("#terminal");
  try {
    const response = await fetch("demo-data.json?v=1");
    if (!response.ok) throw new Error(`demo-data.json: HTTP ${response.status}`);
    createPlayer(container, { data: await response.json(), autoplay: true });
  } catch (error) {
    console.error(error);
    container.textContent = "The terminal replay could not be loaded. The demo video shows the same session.";
  }
}

function setUpScroll() {
  const header = document.querySelector(".top");
  const bar = document.querySelector(".progress");
  let queued = false;
  const update = () => {
    queued = false;
    const range = document.documentElement.scrollHeight - innerHeight;
    bar.style.setProperty("--progress", range > 0 ? Math.min(scrollY / range, 1) : 0);
    header.classList.toggle("is-scrolled", scrollY > 8);
  };
  addEventListener(
    "scroll",
    () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(update);
    },
    { passive: true },
  );
  update();
}

// Only elements still below the viewport are hidden, so nothing on screen or above it flashes.
function setUpReveal() {
  if (reducedMotion.matches || !("IntersectionObserver" in window)) return;
  const observer = new IntersectionObserver(
    (entries) => {
      for (const { target, isIntersecting, boundingClientRect } of entries) {
        if (!isIntersecting && boundingClientRect.top > 0) continue;
        target.classList.add("in");
        observer.unobserve(target);
      }
    },
    { rootMargin: "0px 0px -8% 0px" },
  );
  for (const element of document.querySelectorAll("[data-reveal]")) {
    if (element.getBoundingClientRect().top < innerHeight) continue;
    element.classList.add("reveal");
    observer.observe(element);
  }
}

function setUpReel() {
  const reel = document.querySelector("[data-reel]");
  const toggle = reel.querySelector(".reel-toggle");
  let stopped = false;
  let visible = false;
  const update = () => reel.classList.toggle("paused", stopped || !visible || document.hidden);
  const setMotion = () => {
    reel.classList.toggle("live", !reducedMotion.matches);
    toggle.hidden = reducedMotion.matches;
  };
  toggle.addEventListener("click", () => {
    stopped = !stopped;
    toggle.textContent = stopped ? "Play animation" : "Pause animation";
    update();
  });
  new IntersectionObserver(
    ([entry]) => {
      visible = entry.isIntersecting;
      update();
    },
    { threshold: 0.2 },
  ).observe(reel);
  document.addEventListener("visibilitychange", update);
  reducedMotion.addEventListener("change", setMotion);
  setMotion();
  update();
}

function setUpPointerEffects() {
  if (!finePointer.matches) return;
  for (const card of document.querySelectorAll(".bento .card, .example")) {
    card.classList.add("spot");
    card.addEventListener("pointermove", (event) => {
      const box = card.getBoundingClientRect();
      card.style.setProperty("--mx", `${event.clientX - box.left}px`);
      card.style.setProperty("--my", `${event.clientY - box.top}px`);
    });
  }

  // Offset of the pointer from the middle of a box, from -1 to 1 on each axis.
  const offset = (event, element) => {
    const box = element.getBoundingClientRect();
    return [
      ((event.clientX - box.left) / box.width) * 2 - 1,
      ((event.clientY - box.top) / box.height) * 2 - 1,
    ];
  };

  const follow = (element, apply) => {
    element.addEventListener("pointermove", (event) => {
      if (!reducedMotion.matches) apply(...offset(event, element));
    });
    element.addEventListener("pointerleave", () => apply(0, 0));
  };

  const visual = document.querySelector(".hero-visual");
  follow(visual, (x, y) => {
    visual.style.setProperty("--rx", `${-y * TILT_DEG}deg`);
    visual.style.setProperty("--ry", `${x * TILT_DEG}deg`);
  });

  for (const button of document.querySelectorAll(".button")) {
    follow(button, (x, y) => {
      button.style.setProperty("--bx", `${x * MAGNET_PX}px`);
      button.style.setProperty("--by", `${y * MAGNET_PX}px`);
    });
  }
}

// Without the script every panel is listed under its own heading.
function setUpTabs() {
  for (const root of document.querySelectorAll("[data-tabs]")) {
    const panels = [...root.querySelectorAll(".panel")];
    const list = document.createElement("div");
    list.className = "tablist";
    list.setAttribute("role", "tablist");
    list.setAttribute("aria-label", "Install method");

    const tabs = panels.map((panel) => {
      const tab = document.createElement("button");
      tab.type = "button";
      tab.id = `${panel.id}-tab`;
      tab.textContent = panel.dataset.label;
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-controls", panel.id);
      panel.setAttribute("role", "tabpanel");
      panel.setAttribute("aria-labelledby", tab.id);
      return tab;
    });

    const select = (chosen) => {
      tabs.forEach((tab, i) => {
        tab.setAttribute("aria-selected", String(i === chosen));
        tab.tabIndex = i === chosen ? 0 : -1;
        panels[i].hidden = i !== chosen;
      });
    };

    tabs.forEach((tab, i) => tab.addEventListener("click", () => select(i)));
    list.addEventListener("keydown", (event) => {
      const current = tabs.indexOf(event.target);
      const target = {
        ArrowRight: (current + 1) % tabs.length,
        ArrowLeft: (current - 1 + tabs.length) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (target === undefined) return;
      event.preventDefault();
      select(target);
      tabs[target].focus();
    });

    list.append(...tabs);
    root.prepend(list);
    select(0);
  }
}

setUpCopyButtons();
setUpTabs();
setUpReveal();
setUpScroll();
setUpReel();
setUpPointerEffects();
setUpTerminal();
