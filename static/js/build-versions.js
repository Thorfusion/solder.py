function selectbuildmod(option) {
    if (!selectsearchabledropdown(
        option, "modnames", "build_mod_selection", "build_mod_dropdown", "modversion_dropdown"
    )) {
        return;
    }

    const toggle = document.getElementById("modversion_dropdown");
    const menu = toggle.nextElementSibling;
    document.getElementById("modversion").value = "";
    document.getElementById("add_mod_submit").disabled = true;
    toggle.textContent = "Select version";
    toggle.dataset.integrationUrl = option.dataset.integrationUrl || "";
    delete toggle.dataset.integrationLoaded;
    menu.querySelectorAll("[data-integration-version]").forEach(item => item.remove());
    menu.querySelectorAll("[data-mod-id]").forEach(item => {
        item.hidden = item.dataset.modId !== option.dataset.value;
        item.classList.remove("active");
    });
    if (!toggle.dataset.integrationUrl && !menu.querySelector("button:not([hidden])")) {
        toggle.textContent = "No compatible versions";
        toggle.disabled = true;
    }
    loadintegrationversions(toggle);
}

function changebuildversion(current, selected) {
    if (current !== selected) {
        document.getElementById("selmodver_oldver").value = current;
        document.getElementById("selmodver_ver").value = selected;
        document.getElementById("selmodver_submit").click();
    }
}

function selectbuildversion(event) {
    const item = event.target.closest("button.dropdown-item");
    if (!item) {
        return;
    }
    const menu = event.currentTarget;
    const toggle = menu.previousElementSibling;
    if (toggle.dataset.currentVersion) {
        changebuildversion(toggle.dataset.currentVersion, item.value);
        return;
    }
    menu.querySelector(".active")?.classList.remove("active");
    item.classList.add("active");
    toggle.replaceChildren(...item.cloneNode(true).childNodes);
    document.getElementById("modversion").value = item.value;
    document.getElementById("add_mod_submit").disabled = false;
}

// Native pickers can snapshot their options before a provider responds.
document.addEventListener("show.bs.dropdown", event => {
    if (event.target.matches(".version-dropdown > button")) {
        loadintegrationversions(event.target);
    }
});

async function loadintegrationversions(toggle) {
    const endpoint = toggle.dataset.integrationUrl;
    if (!endpoint || toggle.dataset.integrationLoaded === endpoint) {
        return;
    }
    const menu = toggle.nextElementSibling;
    menu.querySelector('[data-integration-version="status"]')?.remove();
    toggle.dataset.integrationLoaded = endpoint;

    const status = document.createElement("div");
    status.className = "dropdown-item-text text-muted";
    status.setAttribute("role", "status");
    status.textContent = "Loading provider versions...";
    status.setAttribute("data-integration-version", "status");
    menu.appendChild(status);

    try {
        const response = await fetch(endpoint, {
            headers: {"Accept": "application/json"}
        });
        const payload = await response.json();
        // Switching mods removes this request's placeholder, even when switching back.
        if (!status.isConnected) {
            return;
        }
        if (!response.ok) {
            status.textContent = payload.error || "Unable to load provider versions.";
            delete toggle.dataset.integrationLoaded;
            return;
        }

        if (!payload.versions.length) {
            status.textContent = "No additional compatible versions";
            return;
        }

        const badge = document.getElementById("remote-version-badge").content;
        const versions = payload.versions.map(version => {
            const option = document.createElement("button");
            option.type = "button";
            option.className = "dropdown-item";
            option.value = "integration:" + version.id;
            option.title = version.name;
            option.append(version.version, " ", badge.cloneNode(true), version.details);
            option.dataset.integrationVersion = version.id;
            return option;
        });
        status.replaceWith(...versions);
    } catch {
        if (status.isConnected) {
            status.textContent = "Unable to load provider versions.";
            delete toggle.dataset.integrationLoaded;
        }
    } finally {
        if (toggle.getAttribute("aria-expanded") === "true") {
            bootstrap.Dropdown.getInstance(toggle)?.update();
        }
    }
}
