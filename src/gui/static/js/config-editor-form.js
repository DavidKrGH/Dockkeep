(function () {
  "use strict";

  var root = document.documentElement;
  if (root.dataset.configEditorFormInitialized === "true") {
    return;
  }
  root.dataset.configEditorFormInitialized = "true";

  var credentialModeMap = {
    password_env: "env",
    password_file: "file",
    password: "password",
  };

  var cronPreviewDelay = 250;
  var cronPreviewRequests = new WeakMap();

  function updateCredential(select, changed) {
    var wrapper = select.closest("[data-credential-scope]") || select.closest("fieldset");
    if (!wrapper) {
      return;
    }

    var activeCredential = credentialModeMap[select.value] || null;
    wrapper.querySelectorAll("[data-cred]").forEach(function (container) {
      var active = container.dataset.cred === activeCredential;
      container.hidden = !active;
      container.querySelectorAll("input").forEach(function (input) {
        input.disabled = !active;
        if (
          active &&
          changed &&
          (select.dataset.previousMode === "inherit" ||
            select.dataset.previousMode === "unset")
        ) {
          input.value = "";
        }
      });
    });
    select.dataset.previousMode = select.value;
  }

  function updateProvider(select) {
    var wrapper = select.closest("[data-provider]");
    if (!wrapper) {
      return;
    }

    var enabled = select.value === "true";
    wrapper
      .querySelectorAll(
        "[data-provider-fields] input, [data-provider-fields] select, [data-provider-fields] textarea",
      )
      .forEach(function (field) {
        field.disabled = !enabled;
      });
    wrapper.querySelectorAll("[data-provider-test]").forEach(function (button) {
      button.disabled = !enabled;
    });

    if (enabled) {
      wrapper
        .querySelectorAll("[data-provider-fields] details")
        .forEach(function (details) {
          details.open = true;
        });
    }
  }

  function showCronPreview(input, state, message, runs) {
    var wrapper = input.closest("[data-cron-field]");
    var preview = wrapper && wrapper.querySelector("[data-cron-preview]");
    var status = wrapper && wrapper.querySelector("[data-cron-status]");
    var runsList = wrapper && wrapper.querySelector("[data-cron-runs]");
    if (!preview || !status || !runsList) {
      return;
    }

    preview.dataset.state = state;
    status.textContent = message;
    runsList.innerHTML = "";
    runs.forEach(function (run) {
      var item = document.createElement("li");
      item.textContent = run;
      runsList.appendChild(item);
    });
    if (state === "invalid") {
      input.setAttribute("aria-invalid", "true");
    } else {
      input.removeAttribute("aria-invalid");
    }
  }

  // The server computes the runs, so the preview matches the scheduler: same
  // time zone and same handling of clock changes.
  function updateCronPreview(input, delay) {
    var previous = cronPreviewRequests.get(input);
    if (previous) {
      window.clearTimeout(previous.timer);
    }
    var request = {};
    cronPreviewRequests.set(input, request);

    var expression = input.value.trim();
    if (!expression) {
      showCronPreview(input, "empty", "No schedule: manual runs only.", []);
      return;
    }

    function show(state, message, runs) {
      // Ignore answers for a value that has been edited since.
      if (cronPreviewRequests.get(input) === request) {
        showCronPreview(input, state, message, runs);
      }
    }

    request.timer = window.setTimeout(function () {
      fetch("/config/schedule-preview?schedule=" + encodeURIComponent(expression))
        .then(function (response) {
          if (!response.ok) {
            throw new Error("HTTP " + response.status);
          }
          return response.json();
        })
        .then(function (result) {
          if (result.error) {
            show("invalid", result.error, []);
          } else {
            show("valid", "Automatic execution, upcoming runs:", result.runs);
          }
        })
        .catch(function () {
          show("empty", "Preview of upcoming runs is unavailable.", []);
        });
    }, delay);
  }

  function selectedBackend(scope) {
    var form = scope.closest("form");
    var select = form ? form.querySelector('select[name="backend"]') : null;
    return select instanceof HTMLSelectElement ? (select.value || "restic") : "";
  }

  function updateFieldInfo(scope) {
    var button = scope.querySelector("[data-field-info-toggle]");
    var panels = Array.prototype.slice.call(scope.querySelectorAll("[data-field-info-panel]"));
    if (!button || !panels.length) {
      return;
    }

    var backend = selectedBackend(scope);
    var expanded = button.getAttribute("aria-expanded") === "true";
    var visiblePanels = panels.filter(function (panel) {
      return !backend || !panel.dataset.backend || panel.dataset.backend === backend;
    });

    button.hidden = visiblePanels.length === 0;
    if (!visiblePanels.length) {
      button.setAttribute("aria-expanded", "false");
      expanded = false;
    }

    panels.forEach(function (panel) {
      panel.hidden = !expanded || visiblePanels.indexOf(panel) === -1;
    });
  }

  function syncListOverride(container) {
    var valueField = container.querySelector("[data-list-value]");
    var emptyField = container.querySelector("[data-list-empty]");
    if (!valueField || !emptyField) {
      return;
    }
    var hasValue = Boolean(valueField.value.trim());
    var editorDisabled = valueField.dataset.editorDisabled === "true";
    if (hasValue) {
      emptyField.checked = false;
    }
    valueField.disabled = editorDisabled || emptyField.checked;
    emptyField.disabled = editorDisabled || hasValue;
  }

  function initializeListOverrides(scope) {
    scope.querySelectorAll("[data-list-empty]").forEach(function (emptyField) {
      var container = emptyField.closest(".form-field-full");
      if (!container || container.dataset.listOverrideInitialized === "true") {
        return;
      }
      var valueField = container.querySelector("[data-list-value]");
      if (!valueField) {
        return;
      }
      container.dataset.listOverrideInitialized = "true";
      valueField.addEventListener("input", function () {
        syncListOverride(container);
      });
      emptyField.addEventListener("change", function () {
        if (emptyField.checked) {
          valueField.value = "";
        }
        syncListOverride(container);
      });
      syncListOverride(container);
    });
  }

  function initializeConfigEditorForms(scope) {
    initializeListOverrides(scope);
    scope.querySelectorAll("[data-credential-mode]").forEach(function (select) {
      updateCredential(select, false);
    });
    scope.querySelectorAll("[data-provider-toggle]").forEach(function (select) {
      updateProvider(select);
    });
    scope.querySelectorAll("[data-cron-schedule]").forEach(function (input) {
      updateCronPreview(input, 0);
    });
    scope.querySelectorAll("[data-field-info-scope]").forEach(function (container) {
      updateFieldInfo(container);
    });
  }

  document.addEventListener("input", function (event) {
    var target = event.target;
    if (!(target instanceof HTMLInputElement) || !target.matches("[data-cron-schedule]")) {
      return;
    }

    updateCronPreview(target, cronPreviewDelay);
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!(target instanceof HTMLElement) || !target.matches("[data-cron-help-toggle]")) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();

    var wrapper = target.closest("[data-cron-field]");
    var help = wrapper ? wrapper.querySelector("[data-cron-help]") : null;
    if (!help) {
      return;
    }
    var expanded = target.getAttribute("aria-expanded") === "true";
    target.setAttribute("aria-expanded", expanded ? "false" : "true");
    help.hidden = expanded;
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!(target instanceof HTMLElement) || !target.matches("[data-field-info-toggle]")) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();

    var wrapper = target.closest("[data-field-info-scope]");
    if (!wrapper) {
      return;
    }
    var expanded = target.getAttribute("aria-expanded") === "true";
    target.setAttribute("aria-expanded", expanded ? "false" : "true");
    updateFieldInfo(wrapper);
  });

  document.addEventListener("change", function (event) {
    var target = event.target;
    if (!(target instanceof HTMLSelectElement)) {
      return;
    }

    if (target.matches("[data-credential-mode]")) {
      updateCredential(target, true);
      return;
    }

    if (target.matches("[data-provider-toggle]")) {
      updateProvider(target);
      return;
    }

    if (target.matches('select[name="backend"]')) {
      var form = target.closest("form") || document;
      form.querySelectorAll("[data-field-info-scope]").forEach(function (container) {
        updateFieldInfo(container);
      });
    }
  });

  document.addEventListener("htmx:afterSwap", function (event) {
    initializeConfigEditorForms(event.target);
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      initializeConfigEditorForms(document);
    });
  } else {
    initializeConfigEditorForms(document);
  }
}());
