/* Choix du style d'affichage des listes de l'admin (Tableau, Compact, Cartes, Grille).
   Le HTML d'Unfold n'est pas modifié : on pose `data-sd-view` sur #changelist et la CSS
   (sentaa_admin.css) fait le reste. Sélection, tri et édition en ligne restent ceux de
   l'admin. Le choix est mémorisé dans le navigateur, écran par écran. */
(function () {
    "use strict";

    var VIEWS = [
        { id: "table", label: "Tableau", icon: "table_rows" },
        { id: "compact", label: "Compact", icon: "density_small" },
        { id: "cards", label: "Cartes", icon: "view_agenda" },
        { id: "grid", label: "Grille", icon: "grid_view" },
    ];

    // Emplacements du mode Cartes : nom de colonne admin (classe `field-<nom>`).
    var SLOTS = {
        big: ["total_display", "amount_display", "price_display", "applications_count"],
        badge: ["status_label", "courier_status_label"],
        date: ["created_at", "updated_at", "applied_at", "date_joined"],
    };

    // Marque une seule cellule par emplacement ; la première cellule restante renseignée
    // sert de sous-titre. Les classes sont sans effet dans les autres modes.
    function markSlots(row) {
        Object.keys(SLOTS).forEach(function (slot) {
            SLOTS[slot].some(function (field) {
                var cell = row.querySelector(":scope > .field-" + field);
                if (cell) {
                    cell.classList.add("sd-slot-" + slot);
                }
                return Boolean(cell);
            });
        });

        var subtitle = Array.prototype.find.call(row.querySelectorAll(":scope > td"), function (cell) {
            var text = cell.textContent.trim();
            return !/sd-slot-|action-checkbox|actions_holder/.test(cell.className) &&
                !cell.querySelector("input, select, textarea") && text && text !== "-";
        });
        if (subtitle) {
            subtitle.classList.add("sd-slot-sub");
        }

        // « 522 500 FCFA » : l'unité est affichée en petit à côté du chiffre.
        var big = row.querySelector(":scope > .sd-slot-big");
        if (big && !big.children.length) {
            var money = big.textContent.trim().match(/^(.*?)\s*(FCFA)$/);
            // Neutre hors mode Cartes : l'espace d'origine est conservée.
            var unit = document.createElement("span");
            unit.className = "sd-unit";
            if (money) {
                unit.textContent = money[2];
                big.replaceChildren(money[1] + "\u202f", unit);
            } else if (big.classList.contains("field-applications_count")) {
                unit.textContent = big.dataset.label;
                big.append(unit);
            }
        }
    }

    function storageKey() {
        var model = Array.prototype.filter.call(document.body.classList, function (name) {
            return name.indexOf("app-") === 0 || name.indexOf("model-") === 0;
        });
        return "sentaa:view:" + model.join(":");
    }

    function readView(key) {
        try {
            var stored = window.localStorage.getItem(key);
            return VIEWS.some(function (view) { return view.id === stored; }) ? stored : "table";
        } catch (error) {
            return "table";
        }
    }

    function saveView(key, view) {
        try {
            window.localStorage.setItem(key, view);
        } catch (error) {
            /* Stockage indisponible (navigation privée) : le choix vaut pour cette page. */
        }
    }

    function init() {
        var changelist = document.getElementById("changelist");
        var form = document.getElementById("changelist-form");
        var table = document.getElementById("result_list");
        if (!changelist || !form || !table) {
            return;
        }

        var wrapper = table.closest("[data-simplebar]") || table.parentElement;
        wrapper.classList.add("sd-results");
        Array.prototype.forEach.call(table.querySelectorAll("tbody tr.data-row"), markSlots);

        var key = storageKey();
        var switcher = document.createElement("div");
        switcher.className = "sd-views";
        switcher.setAttribute("role", "group");
        switcher.setAttribute("aria-label", "Style d'affichage");

        function apply(view) {
            changelist.setAttribute("data-sd-view", view);
            Array.prototype.forEach.call(switcher.children, function (button) {
                button.setAttribute("aria-pressed", String(button.dataset.view === view));
            });
        }

        VIEWS.forEach(function (view) {
            var button = document.createElement("button");
            button.type = "button";
            button.dataset.view = view.id;
            button.title = view.label;
            button.setAttribute("aria-label", view.label);

            var icon = document.createElement("span");
            icon.className = "material-symbols-outlined";
            icon.setAttribute("aria-hidden", "true");
            icon.textContent = view.icon;

            var text = document.createElement("span");
            text.className = "sd-views-label";
            text.textContent = view.label;

            button.append(icon, text);
            button.addEventListener("click", function () {
                apply(view.id);
                saveView(key, view.id);
            });
            switcher.appendChild(button);
        });

        form.parentElement.prepend(switcher);
        apply(readView(key));
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
