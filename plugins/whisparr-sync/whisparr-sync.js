(function () {
  "use strict";

  // Stash runs plugin scripts again after every library scan.
  if (window.whisparrSyncLoaded) return;
  window.whisparrSyncLoaded = true;

  const { React, ReactDOM, GQL, hooks, libraries, patch } = window.PluginApi;
  const { useCallback, useEffect, useLayoutEffect, useRef, useState } = React;
  const { Button, Modal } = libraries.Bootstrap;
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

  const STATUS = gql`
    mutation WhisparrSyncStatus($args: Map) {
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

    const isOwnJob = useCallback(
      (job) => job.description.endsWith(`Whisparr Sync: scene ${sceneId}`),
      [sceneId]
    );

    const loadStatus = useCallback(async () => {
      let result;
      try {
        const res = await client.mutate({
          mutation: STATUS,
          variables: { args: { mode: "status", scene_id: sceneId } },
        });
        result = res.data.runPluginOperation;
        // With console logging on, the answer is the last line of the output.
        if (typeof result === "string") result = JSON.parse(result.trim().split("\n").pop()).output;
      } catch (e) {
        result = { state: "failed", message: String(e) };
      }
      if (mounted.current) setStatus(result);
      return result;
    }, [client, sceneId]);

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
        if (result.state === "conflict") {
          warn("Whisparr already has another file for this scene. Nothing was moved.");
        } else if (result.state === "ready" && result.dryRun) {
          warn("Whisparr Sync: dry run is on, nothing was changed.");
        } else if (["ready", "failed"].includes(result.state) && job.status !== "CANCELLED") {
          setStatus({ ...result, state: "failed" });
          warn(`Whisparr Sync failed. ${result.message ?? "See Stash's log."}`);
        }
      });
    }, [event, isOwnJob, loadStatus, toast]);

    function sync() {
      setRunning(true);
      client
        .mutate({
          mutation: SYNC,
          variables: {
            args: { scene_id: sceneId },
            description: `Whisparr Sync: scene ${sceneId}`,
          },
        })
        .catch((e) => {
          setRunning(false);
          toast({ content: `Whisparr Sync failed. ${e}`, variant: "danger", delay: 6000 });
        });
    }

    function onClick() {
      if (status.state === "imported") window.open(status.link, "_blank", "noopener");
      else if (status.state === "conflict") setShowFiles(true);
      else sync();
    }

    if (!host || status?.state === "none") return null;
    const [color, label] = LOOKS[running ? "running" : status?.state] ?? ["text-muted", "Asking Whisparr"];
    const title = !running && status?.state === "failed" && status.message ? `${label}: ${status.message}` : label;

    return h(
      React.Fragment,
      null,
      ReactDOM.createPortal(
        h(
          Button,
          {
            className: "minimal whisparr-sync-button",
            variant: "secondary",
            title,
            "aria-label": title,
            disabled: running || !status,
            onClick,
          },
          h(FontAwesomeIcon, { icon: faRightLeft, className: `fa-icon ${color}`, spin: running })
        ),
        host
      ),
      h(
        Modal,
        { show: showFiles, onHide: () => setShowFiles(false) },
        h(Modal.Header, { closeButton: true }, "Whisparr already has a different file"),
        h(
          Modal.Body,
          { className: "text-break" },
          h("p", null, "Nothing was moved. Decide which file to keep, then remove the other one."),
          status?.whisparrFile
            ? h(
                React.Fragment,
                null,
                h("p", null, h("strong", null, "Whisparr: "), status.whisparrFile),
                h("p", null, h("strong", null, "Stash: "), status.stashFile)
              )
            : h("p", null, status?.message)
        ),
        h(
          Modal.Footer,
          null,
          h(Button, { href: status?.link, target: "_blank", rel: "noopener noreferrer" }, "Open in Whisparr")
        )
      )
    );
  }

  patch.after("ScenePage", (props, ...rest) =>
    h(React.Fragment, null, rest[rest.length - 1], h(SyncButton, { key: props.scene.id, scene: props.scene }))
  );
})();
