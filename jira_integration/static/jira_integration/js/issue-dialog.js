(() => {
    const dialog = document.getElementById("issue-dialog");
    const list = document.getElementById("jira-board") || document.getElementById("jira-backlog");
    if (!dialog || !list || typeof dialog.showModal !== "function") return;

    const root = dialog.querySelector("#jira-issue");
    const title = document.getElementById("issue-dialog-title");
    const pageLink = document.getElementById("issue-page-link");
    const close = document.getElementById("issue-dialog-close");
    let trigger = null;
    let backdropPressed = false;

    list.addEventListener("click", (event) => {
        const link = event.target.closest(".jira-task-card > a");
        if (!link || !list.contains(link) || event.defaultPrevented || event.button !== 0
            || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey
            || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;

        event.preventDefault();
        trigger = link;
        const key = link.textContent.trim();
        title.textContent = `Задача ${key}`;
        pageLink.href = link.href;
        const login = document.getElementById("issue-login");
        const loginUrl = new URL(login.href);
        loginUrl.searchParams.set("next", new URL(link.href).pathname);
        login.href = loginUrl.href;
        dialog.showModal();
        document.body.classList.add("jira-modal-open");
        dialog.querySelector(".jira-issue-dialog-body").scrollTop = 0;
        root.dispatchEvent(new CustomEvent("jira:load-issue", {
            detail: {url: dialog.dataset.apiUrlTemplate.replace("ISSUEKEY", encodeURIComponent(key))},
        }));
    });

    close.addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => {
        root.dispatchEvent(new Event("jira:clear-issue"));
        document.body.classList.remove("jira-modal-open");
        backdropPressed = false;
        if (trigger?.isConnected) trigger.focus({preventScroll: true});
        trigger = null;
    });

    function isBackdrop(event) {
        const rect = dialog.getBoundingClientRect();
        return event.target === dialog && (event.clientX < rect.left || event.clientX > rect.right
            || event.clientY < rect.top || event.clientY > rect.bottom);
    }
    dialog.addEventListener("pointerdown", (event) => { backdropPressed = isBackdrop(event); });
    dialog.addEventListener("click", (event) => {
        if (backdropPressed && isBackdrop(event)) dialog.close();
        backdropPressed = false;
    });
})();
