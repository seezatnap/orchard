"use strict";
const OrchardDocs = (() => {
  const root = document.getElementById("documentation");
  const saved = document.getElementById("offlineGuides");
  const standalone = !document.getElementById("docsTab");
  const pages = new Map(),
    index = [];
  const groups = {
    "Get started": [
      ["quickstart", "First job"],
      ["coordinator", "Mac coordinator"],
      ["access", "Workers & access keys"],
      ["access/connect-a-linux-worker", "Linux worker setup"],
    ],
    "Job management": [
      ["agent", "Agent CLI & troubleshooting"],
      ["jobs", "Python SDK"],
      ["http/wait-for-results", "Wait for results"],
      ["jobs/control-execution", "Stop, retry & prioritize"],
      ["jobs/inspect-history", "History & metrics"],
      ["jobs/memory-warnings", "Memory warnings"],
      ["jobs/async-python-and-errors", "Async Python"],
      ["jobs/cli", "Command line"],
      ["jobs/signed-completion-webhooks", "Webhooks"],
    ],
    "Storage & deployment": [
      ["r2", "Cloudflare R2"],
      ["operations", "Setup & operations"],
    ],
    Reference: [
      ["http", "REST API"],
      ["http/endpoints", "All endpoints"],
    ],
  };
  const slug = (text) =>
    text
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "");
  const $ = (selector) => root.querySelector(selector);
  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function link(target, label) {
    const a = element("a", label);
    a.href = "#docs/" + target;
    return a;
  }
  async function fetchDoc(path, format = "json") {
    const response = await fetch(path, { credentials: "omit" });
    if (!response.ok) throw Error("Cannot load " + path);
    return response[format]();
  }
  let loading, library, schemaUrl;
  async function load() {
    if (saved) return JSON.parse(saved.textContent);
    const [guides, spec] = await Promise.all([
      fetchDoc("/docs/guides"),
      fetchDoc("/openapi.json"),
    ]);
    return { guides, spec, origin: location.origin };
  }
  // Only public documentation is serialized. The dashboard DOM and its session
  // never enter the saved file.
  async function download(button) {
    button.disabled = true;
    try {
      const [common, css, script] = await Promise.all(
        ["/style.css", "/docs.css", "/docs.js"].map((path) =>
          fetchDoc(path, "text"),
        ),
      );
      const styles =
        common.replaceAll("url(/landscape.svg)", "none") + "\n" + css;
      const content = element(
        "script",
        JSON.stringify(library).replaceAll("<", "\\u003c"),
      );
      content.id = "offlineGuides";
      content.type = "application/json";
      const html = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<title>Orchard documentation</title>",
        element("style", styles).outerHTML,
        '</head><body><main class="wrap" id="documentation"></main>',
        content.outerHTML,
        element("script", script).outerHTML,
        "</body></html>",
      ];
      const a = element("a");
      a.href = URL.createObjectURL(
        new Blob(html, {
          type: "text/html;charset=utf-8",
        }),
      );
      a.download = "Orchard-docs-" + library.spec.info.version + ".html";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
    } catch {
      $(".docNotice").textContent =
        "Could not save the guides. Reconnect to the coordinator and try again.";
    } finally {
      button.disabled = false;
    }
  }
  function snippet(pre, label) {
    const header = element("div", undefined, "snippetBar");
    header.append(element("span", label || "Code"));
    const button = element("button", "Copy");
    button.type = "button";
    button.onclick = async () => {
      const text = pre.textContent.replace(/\n$/, "");
      try {
        await navigator.clipboard.writeText(text);
        button.textContent = "Copied";
      } catch {
        const range = document.createRange();
        range.selectNodeContents(pre);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        button.textContent = document.execCommand("copy")
          ? "Copied"
          : "Selected · use Copy";
      }
      setTimeout(() => (button.textContent = "Copy"), 1800);
    };
    header.append(button);
    const box = element("div", undefined, "docSnippet");
    pre.replaceWith(box);
    box.append(header, pre);
  }

  function addEndpoints(page, spec) {
    const schema = element("a", "Download OpenAPI schema ↓", "schemaLink");
    schema.href = schemaUrl;
    schema.download = "orchard-openapi.json";
    page.append(schema);
    for (const [path, methods] of Object.entries(spec.paths)) {
      for (const [verb, op] of Object.entries(methods)) {
        if (!op.security) continue;
        const item = element("details", undefined, "operation");
        const title = verb.toUpperCase() + " " + path;
        const header = element("summary");
        header.append(
          element("b", verb.toUpperCase(), verb),
          element("code", path),
          element("span", op.summary),
        );
        item.append(header);
        if (op.description) item.append(element("p", op.description));
        const schemaFor = (entry) =>
          entry?.content?.["application/json"]?.schema;
        const definition = {
          parameters: op.parameters,
          body: schemaFor(op.requestBody),
          response: schemaFor(op.responses["200"]),
          ...(op.responses["202"] ? { pending: op.responses["202"].description } : {}),
          errors: Object.keys(op.responses).filter((k) => +k >= 400),
        };
        const content = JSON.stringify(
          definition,
          (_, value) =>
            value?.$ref
              ? spec.components.schemas[value.$ref.split("/").pop()] || value
              : value,
          2,
        );
        const pre = element("pre", content);
        item.append(pre);
        snippet(pre, "JSON schema");
        const id = slug(title);
        item.id = "doc-http-" + id;
        index.push({
          target: "http/" + id,
          title,
          section: "REST API",
          text: [op.summary, op.description, content].join(" "),
          preview: op.description || op.summary,
        });
        page.append(item);
      }
    }
  }
  function buildPage(key, markup) {
    const page = element("div", undefined, "docPage");
    page.hidden = true;
    // HTML comes exclusively from the coordinator's fixed list of escaped Markdown guides.
    page.innerHTML = markup;
    const title = page.querySelector("h1").textContent;
    for (const a of page.querySelectorAll("a")) {
      const href = a.getAttribute("href");
      if (href === "/orchard-agent.pyz") {
        a.href = library.origin + href;
        a.download = "orchard-agent.pyz";
      } else if (href.startsWith("https://")) {
        a.target = "_blank";
        a.rel = "noopener noreferrer";
      } else {
        const [file, section] = href.split("#");
        a.href =
          "#docs/" +
          (file ? file.replace(/\.md$/i, "").toLowerCase() : key) +
          (section ? "/" + section : "");
      }
    }
    for (const code of page.querySelectorAll("pre code")) {
      code.textContent = code.textContent.replaceAll(
        "http://127.0.0.1:8787",
        library.origin,
      );
    }
    let section;
    for (const node of page.children) {
      if (/^H[123]$/.test(node.tagName)) {
        const id = node.tagName === "H1" ? "" : slug(node.textContent);
        if (id) node.id = "doc-" + key + "-" + id;
        section = {
          target: key + (id ? "/" + id : ""),
          title: node.textContent,
          section: title,
          text: "",
        };
        index.push(section);
      } else if (section) section.text += " " + node.textContent;
    }
    for (const pre of page.querySelectorAll("pre")) {
      snippet(
        pre,
        pre.firstElementChild?.className
          .replace("language-", "")
          .replace(/^text$/, "Coordinator URL"),
      );
    }
    for (const table of page.querySelectorAll("table")) {
      const container = element("div", undefined, "docTable");
      table.replaceWith(container);
      container.append(table);
    }
    if (key === "http") addEndpoints(page, library.spec);
    $(".docPages").append(page);
    pages.set(key, page);
  }
  function setup() {
    root.innerHTML = `
      <div class="docTop"><h1>Documentation</h1><span class="count"></span>
        <div class="docFind"><svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="10" cy="10" r="6.5"/><path d="m15 15 6 6"/></svg>
        <input type="search" aria-label="Search documentation" placeholder="Search guides and endpoints…"><kbd>/</kbd></div>
        <button class="saveDocs"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/></svg>Save offline</button>
      </div>
      <div class="docNotice" role="status"></div>
      <div class="docLayout">
        <aside class="docSidebar" aria-label="Documentation topics"><select aria-label="Choose topic"></select><div class="docLinks"></div></aside>
        <div class="docPages"><div class="docResults" hidden></div></div>
      </div>`;
    $(".docTop .count").textContent =
      "v" + library.spec.info.version + (saved ? " · Offline" : "");
    $(".saveDocs").hidden = !!saved;
    $(".saveDocs").onclick = (e) => download(e.currentTarget);
    const select = $(".docSidebar select");
    select.add(new Option("Choose a topic", ""));
    select.onchange = () => {
      if (select.value) go(select.value);
      else display();
    };
    for (const [name, items] of Object.entries(groups)) {
      $(".docLinks").append(element("h2", name));
      const group = element("optgroup");
      group.label = name;
      for (const [target, label] of items) {
        const a = link(target, label);
        a.dataset.topic = target;
        $(".docLinks").append(a);
        group.append(new Option(label, target));
      }
      select.append(group);
    }
    schemaUrl = URL.createObjectURL(
      new Blob([JSON.stringify(library.spec, null, 2)], {
        type: "application/json",
      }),
    );
    for (const [name, markup] of Object.entries(library.guides))
      buildPage(name.toLowerCase(), markup);
    const field = $(".docFind input");
    field.oninput = search;
    field.onkeydown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        field.value = "";
        search();
      }
      if (e.key === "Enter" && field.value.trim()) $(".docResults a")?.click();
    };
    root.onclick = (e) => {
      const a = e.target.closest('a[href^="#docs/"]');
      if (a && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        go(a.hash.slice(6));
      }
    };
    document.addEventListener("keydown", (e) => {
      if (
        !root.hidden &&
        !document.querySelector("dialog[open]") &&
        e.key === "/" &&
        !e.ctrlKey &&
        !e.metaKey &&
        !e.altKey &&
        !e.target.matches("input,textarea,select")
      ) {
        e.preventDefault();
        field.focus();
        field.select();
      }
    });
  }
  function go(target) {
    if (location.hash === "#docs/" + target) display();
    else location.hash = "docs/" + target;
  }
  function display() {
    const [, pageKey, section] = location.hash.split("/");
    const key = pages.has(pageKey) ? pageKey : "quickstart";
    $(".docFind input").value = "";
    $(".docResults").hidden = true;
    for (const [name, body] of pages) body.hidden = name !== key;
    const links = [...root.querySelectorAll("[data-topic]")];
    const exact = links.find((a) => a.dataset.topic === key + "/" + section);
    const selected = exact?.dataset.topic || key;
    for (const a of links) {
      if (a.dataset.topic === selected) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
    $(".docSidebar select").value = selected;
    const target =
      section && document.getElementById("doc-" + key + "-" + section);
    if (target) {
      if (target.tagName === "DETAILS") target.open = true;
      target.scrollIntoView({ block: "start" });
    } else window.scrollTo(0, 0);
  }
  function search() {
    const query = $(".docFind input").value.trim().toLowerCase();
    if (!query) return display();
    const results = $(".docResults");
    for (const page of pages.values()) page.hidden = true;
    results.hidden = false;
    $(".docSidebar select").value = "";
    const terms = query.split(/\s+/);
    const matches = index
      .filter((row) =>
        terms.every((term) =>
          (row.title + " " + row.text).toLowerCase().includes(term),
        ),
      )
      .sort(
        (a, b) =>
          Number(b.title.toLowerCase().includes(query)) -
          Number(a.title.toLowerCase().includes(query)),
      );
    results.replaceChildren(
      element(
        "h2",
        matches.length + " result" + (matches.length === 1 ? "" : "s"),
      ),
    );
    if (!matches.length)
      results.append(
        element(
          "p",
          "Try a command, setting or endpoint such as --logs, CORS or /jobs.",
        ),
      );
    for (const match of matches) {
      const a = link(match.target, "");
      const text = (match.preview || match.text).replace(/\s+/g, " ").trim();
      const start = Math.max(0, text.toLowerCase().indexOf(terms[0]) - 48);
      a.append(
        element("small", match.section),
        element("b", match.title),
        element(
          "span",
          (start ? "…" : "") +
            text.slice(start, start + 175) +
            (text.length > start + 175 ? "…" : ""),
        ),
      );
      results.append(a);
    }
  }
  async function open() {
    if (!loading) {
      root.textContent = "Loading documentation…";
      loading = load().then((value) => {
        library = value;
        setup();
      });
    }
    try {
      await loading;
      if (!root.hidden) display();
    } catch {
      loading = null;
      const retry = element("button", "Retry");
      retry.onclick = open;
      root.replaceChildren(
        element(
          "p",
          "Documentation could not load. Check the coordinator connection.",
        ),
        retry,
      );
    }
  }
  if (standalone) {
    addEventListener("hashchange", open);
    open();
  }
  return { open };
})();
