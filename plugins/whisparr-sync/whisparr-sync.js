(function () {
  "use strict";

  // Stash can run plugin scripts again when several scans finish in quick succession.
  if (window.whisparrSyncLoaded) return;
  window.whisparrSyncLoaded = true;

  const { React, ReactDOM, GQL, hooks, libraries, patch } = window.PluginApi;
  const { useCallback, useEffect, useLayoutEffect, useRef, useState } = React;
  const { Button, Form, Modal, OverlayTrigger, Table, Tooltip } = libraries.Bootstrap;
  const { Link, useHistory } = libraries.ReactRouterDOM;
  const { gql, useApolloClient } = libraries.Apollo;
  const { FontAwesomeIcon } = libraries.ReactFontAwesome;
  const { faRightLeft } = libraries.FontAwesomeSolid;
  const h = React.createElement;
  const announced = new Set();

  // Tells the user when a sync has to copy the file. Only a copy reports progress.
  function CopyNotice() {
    const { toast } = hooks.useToast();
    const { data } = GQL.useJobsSubscribeSubscription();
    const job = data?.jobsSubscribe?.job;

    useEffect(() => {
      if (job?.status !== "RUNNING" || !(job.progress > 0)) return;
      if (!job.description.includes("Whisparr Sync: scene") || announced.has(job.id)) return;
      announced.add(job.id);
      toast({
        content:
          "Whisparr Sync is copying the file in the background. Stash refreshes briefly when it is done.",
        delay: 8000,
      });
    }, [job, toast]);

    return null;
  }

  patch.before("MainNavBar.UtilityItems", (props) => [
    {
      ...props,
      children: h(React.Fragment, null, props.children, h(CopyNotice)),
    },
  ]);

  const OPERATION = gql`
    mutation WhisparrSyncOperation($args: Map) {
      runPluginOperation(plugin_id: "whisparr-sync", args: $args)
    }
  `;
  const SYNC = gql`
    mutation WhisparrSyncScene($args: Map, $description: String) {
      runPluginTask(plugin_id: "whisparr-sync", description: $description, args_map: $args)
    }
  `;
  const QUEUE = gql`
    query WhisparrSyncQueue {
      jobQueue {
        id
        description
      }
    }
  `;

  const LOOKS = {
    ready: ["", "Move this scene's file into Whisparr"],
    running: ["", "Whisparr Sync is running"],
    imported: ["text-success", "In Whisparr. Click to open it there"],
    conflict: ["text-warning", "Whisparr already has a different file for this scene"],
    failed: ["text-danger", "Whisparr Sync failed. Click to try again"],
  };

  const CODECS = { h264: "H.264", hevc: "HEVC", av1: "AV1" };
  const bytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(2)} GB` : `${Math.round(n / 1e6)} MB`);
  const clock = (seconds) => {
    const t = Math.round(seconds);
    const pad = (n) => String(n).padStart(2, "0");
    const minutes = Math.floor(t / 60) % 60;
    return t >= 3600
      ? `${Math.floor(t / 3600)}:${pad(minutes)}:${pad(t % 60)}`
      : `${minutes}:${pad(t % 60)}`;
  };
  const ROWS = [
    ["Resolution", (f) => f.width && `${f.width} × ${f.height}`],
    ["Size", (f) => f.size && bytes(f.size)],
    ["Codec", (f) => f.video_codec && (CODECS[f.video_codec] ?? f.video_codec)],
    ["Bitrate", (f) => f.bit_rate && `${(f.bit_rate / 1e6).toFixed(1)} Mbit/s`],
    ["Duration", (f) => f.duration && clock(f.duration)],
    ["File", (f) => f.path],
  ];

  // Compares both files of a conflict and lets the user decide. Nothing is
  // preselected, and a choice that deletes a file is confirmed separately.
  function ConflictMenu({ status, onClose, onChoose }) {
    const [choice, setChoice] = useState(null);
    const [confirming, setConfirming] = useState(false);
    const { stash, whisparr } = status.files;
    const unknown = !whisparr.scene && "Stash doesn't know Whisparr's file yet. Scan Whisparr's folder first.";
    const CHOICES = {
      keep_whisparr: {
        label: "Keep Whisparr's file, delete this one",
        help: "The two scenes in Stash become one.",
        blocked: unknown,
        deletes: stash.path,
      },
      replace: {
        label: "Use this file in Whisparr, delete Whisparr's",
        help: "This file moves into Whisparr. The two scenes in Stash become one.",
        blocked: !status.canMove && "MOVE_FILES is off in the plugin's settings.",
        deletes: whisparr.path,
      },
      keep_both: {
        label: "Keep both files",
        help: "Both stay where they are, as one scene in Stash. Whisparr only knows its own file.",
        blocked: unknown,
      },
    };
    const apart = Math.abs(whisparr.duration - stash.duration);
    const larger = (a, b) => a.width * a.height > b.width * b.height && " ✓";
    const sceneLink = (file) => file.scene && h(Link, { to: `/scenes/${file.scene}`, target: "_blank" }, "Stash");

    if (confirming)
      return h(
        React.Fragment,
        null,
        h(Modal.Header, null, "Delete this file?"),
        h(
          Modal.Body,
          { className: "text-break" },
          h("p", null, `${CHOICES[choice].label}. This can't be undone.`),
          h("p", null, h("strong", null, "Will be deleted: "), CHOICES[choice].deletes)
        ),
        h(
          Modal.Footer,
          null,
          // Own keys and the focus on "Back": pressing Enter twice must not delete.
          h(Button, { key: "back", variant: "secondary", autoFocus: true, onClick: () => setConfirming(false) }, "Back"),
          h(Button, { key: "delete", variant: "danger", onClick: () => onChoose(choice) }, "Delete")
        )
      );

    return h(
      React.Fragment,
      null,
      h(Modal.Header, { closeButton: true }, "Whisparr already has a different file"),
      h(
        Modal.Body,
        null,
        h(
          Table,
          { size: "sm", className: "whisparr-sync-compare text-break" },
          h(
            "thead",
            null,
            h("tr", null, h("th"), h("th", { scope: "col" }, "In Whisparr"), h("th", { scope: "col" }, "This scene"))
          ),
          h(
            "tbody",
            null,
            ROWS.map(([name, show]) =>
              h(
                "tr",
                { key: name },
                h("th", { scope: "row" }, name),
                h("td", null, show(whisparr) || "unknown", name === "Resolution" && larger(whisparr, stash)),
                h("td", null, show(stash) || "unknown", name === "Resolution" && larger(stash, whisparr))
              )
            ),
            h(
              "tr",
              null,
              h("th", { scope: "row" }, "Open in"),
              h(
                "td",
                null,
                sceneLink(whisparr),
                whisparr.scene && " · ",
                h("a", { href: status.link, target: "_blank", rel: "noopener noreferrer" }, "Whisparr")
              ),
              h("td", null, sceneLink(stash))
            )
          )
        ),
        apart >= 2 &&
          h(
            "p",
            { className: "text-warning" },
            `The durations differ by ${Math.round(apart)} seconds. Check that it's the same video.`
          ),
        status.dryRun && h("p", { className: "text-warning" }, "Dry run is on, so nothing can be changed."),
        Object.entries(CHOICES).map(([id, { label, help, blocked }]) =>
          h(
            Form.Check,
            { key: id, type: "radio", id: `whisparr-sync-${id}`, className: "mb-2" },
            h(Form.Check.Input, {
              type: "radio",
              name: "whisparr-sync-choice",
              checked: choice === id,
              disabled: !!blocked || status.dryRun,
              onChange: () => setChoice(id),
            }),
            h(Form.Check.Label, null, label, h("small", { className: "d-block text-muted" }, blocked || help))
          )
        )
      ),
      h(
        Modal.Footer,
        null,
        h(Button, { variant: "secondary", onClick: onClose }, "Decide later"),
        h(
          Button,
          {
            disabled: !choice,
            onClick: () => (CHOICES[choice].deletes ? setConfirming(true) : onChoose(choice)),
          },
          "Continue"
        )
      )
    );
  }

  function SyncButton({ scene }) {
    const sceneId = Number(scene.id);
    const client = useApolloClient();
    const { toast } = hooks.useToast();
    const { data } = GQL.useJobsSubscribeSubscription();
    const event = data?.jobsSubscribe;
    const [host, setHost] = useState(null);
    const [status, setStatus] = useState(null);
    const [running, setRunning] = useState(false);
    const [showFiles, setShowFiles] = useState(false);
    const mounted = useRef(true);
    const finishedJob = useRef(null);
    const replacing = useRef(null);
    const history = useHistory();

    const isOwnJob = useCallback(
      (job) => job.description.endsWith(`Whisparr Sync: scene ${sceneId}`),
      [sceneId]
    );

    const runPlugin = useCallback(
      async (args) => {
        const res = await client.mutate({ mutation: OPERATION, variables: { args } });
        const result = res.data.runPluginOperation;
        // With console logging on, the answer is the last line of the output.
        return typeof result === "string" ? JSON.parse(result.trim().split("\n").pop()).output : result;
      },
      [client]
    );

    const loadStatus = useCallback(async () => {
      let result;
      try {
        result = await runPlugin({ mode: "status", scene_id: sceneId });
      } catch (e) {
        result = { state: "failed", message: String(e) };
      }
      if (mounted.current) setStatus(result);
      return result;
    }, [runPlugin, sceneId]);

    // The toolbar can't be patched, so the button gets its own place in it.
    useLayoutEffect(() => {
      const group = document.querySelector(".scene-toolbar .scene-toolbar-group:last-child");
      if (!group) return undefined;
      const place = document.createElement("span");
      group.insertBefore(place, group.lastElementChild);
      setHost(place);
      return () => place.remove();
    }, []);

    useEffect(() => {
      mounted.current = true;
      client
        .query({ query: QUEUE, fetchPolicy: "no-cache" })
        .then((res) => mounted.current && (res.data.jobQueue ?? []).some(isOwnJob) && setRunning(true))
        .catch(() => {});
      return () => {
        mounted.current = false;
      };
    }, [client, isOwnJob]);

    const stashIds = scene.stash_ids.map((s) => s.stash_id).join();
    useEffect(() => {
      loadStatus();
    }, [loadStatus, stashIds, scene.files[0]?.path]);

    useEffect(() => {
      const job = event?.job;
      if (!job || !isOwnJob(job) || finishedJob.current === job.id) return;
      if (event.type !== "REMOVE" && ["READY", "RUNNING", "STOPPING"].includes(job.status)) {
        setRunning(true);
        return;
      }
      finishedJob.current = job.id;
      loadStatus().then((result) => {
        if (!mounted.current) return;
        setRunning(false);
        const warn = (content) => toast({ content, variant: "warning", delay: 6000 });
        const replaced = replacing.current === job.id;
        if (replaced && result.state === "imported") {
          toast({ content: "Whisparr now has this file.", variant: "success" });
        } else if (replaced && result.state === "conflict") {
          warn("Whisparr's file was not replaced. Stash's log says why.");
        } else if (result.state === "conflict") {
          warn("Whisparr already has another file for this scene. Nothing was moved.");
        } else if (result.state === "ready" && result.dryRun) {
          warn("Whisparr Sync: dry run is on, nothing was changed.");
        } else if (["ready", "failed"].includes(result.state) && job.status !== "CANCELLED") {
          setStatus({ ...result, state: "failed" });
          warn(`Whisparr Sync failed. ${result.message ?? "See Stash's log."}`);
        }
      });
    }, [event, isOwnJob, loadStatus, toast]);

    function fail(e) {
      if (mounted.current) setRunning(false);
      toast({ content: `Whisparr Sync failed. ${e.message ?? e}`, variant: "danger", delay: 8000 });
    }

    function sync(args) {
      setRunning(true);
      return client
        .mutate({
          mutation: SYNC,
          variables: {
            args: { scene_id: sceneId, ...args },
            description: `Whisparr Sync: scene ${sceneId}`,
          },
        })
        .then((res) => res.data.runPluginTask)
        .catch(fail);
    }

    async function resolve(choice) {
      setShowFiles(false);
      const args = { resolve: { choice, expected: status.expected } };
      // Replacing may copy a large file, so it runs as a background task.
      if (choice === "replace") {
        replacing.current = await sync(args);
        return;
      }
      setRunning(true);
      try {
        const result = await runPlugin({ scene_id: sceneId, ...args });
        if (!result.ok) {
          await loadStatus();
          throw new Error(result.message);
        }
      } catch (e) {
        fail(e);
        return;
      }
      toast({
        content: choice === "keep_both" ? "Both files are kept in this scene." : "Whisparr's file is kept, the other one is deleted.",
        variant: "success",
      });
      // This scene is now part of the other one.
      const other = status.files.whisparr.scene;
      if (mounted.current) history.push(`/scenes/${other}`);
      for (const id of [other, scene.id]) client.cache.evict({ id: `Scene:${id}` });
    }

    function onClick() {
      if (status.state === "imported") window.open(status.link, "_blank", "noopener");
      else if (status.state === "conflict") setShowFiles(true);
      else sync();
    }

    if (!host || status?.state === "none") return null;
    const [color, label] = LOOKS[running ? "running" : status?.state] ?? ["text-muted", "Asking Whisparr"];
    const title = !running && status?.state === "failed" && status.message ? `${label}: ${status.message}` : label;

    const disabled = running || !status;
    const icon = h(FontAwesomeIcon, { icon: faRightLeft, className: `fa-icon ${color}` });

    return h(
      React.Fragment,
      null,
      ReactDOM.createPortal(
        h(
          OverlayTrigger,
          {
            placement: "bottom",
            trigger: "hover",
            overlay: h(Tooltip, { id: "whisparr-sync-tooltip" }, title),
          },
          // A disabled button gets no mouse events, so the tooltip belongs to this span.
          h(
            "span",
            null,
            h(
              Button,
              {
                className: "minimal whisparr-sync-button",
                variant: "secondary",
                "aria-label": title,
                disabled,
                style: disabled ? { pointerEvents: "none" } : undefined,
                onClick,
              },
              running ? h("span", { className: "whisparr-sync-arrows" }, icon, icon) : icon
            )
          )
        ),
        host
      ),
      h(
        Modal,
        { show: showFiles, size: "lg", onHide: () => setShowFiles(false) },
        status?.files
          ? h(ConflictMenu, { status, onClose: () => setShowFiles(false), onChoose: resolve })
          : h(
              React.Fragment,
              null,
              h(Modal.Header, { closeButton: true }, "Whisparr already has a different file"),
              h(Modal.Body, { className: "text-break" }, status?.message),
              h(
                Modal.Footer,
                null,
                h(Button, { href: status?.link, target: "_blank", rel: "noopener noreferrer" }, "Open in Whisparr")
              )
            )
      )
    );
  }

  patch.after("ScenePage", (props, ...rest) =>
    h(React.Fragment, null, rest[rest.length - 1], h(SyncButton, { key: props.scene.id, scene: props.scene }))
  );
})();
