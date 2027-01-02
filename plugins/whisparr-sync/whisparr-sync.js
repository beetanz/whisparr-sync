(function () {
  "use strict";

  // Stash can run plugin scripts again when several scans finish in quick succession.
  if (window.whisparrSyncLoaded) return;
  window.whisparrSyncLoaded = true;

  const { React, GQL, hooks, patch } = window.PluginApi;
  const announced = new Set();

  // Tells the user when a sync has to copy the file. Only a copy reports progress.
  function CopyNotice() {
    const { toast } = hooks.useToast();
    const { data } = GQL.useJobsSubscribeSubscription();
    const job = data?.jobsSubscribe?.job;

    React.useEffect(() => {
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
      children: React.createElement(
        React.Fragment,
        null,
        props.children,
        React.createElement(CopyNotice)
      ),
    },
  ]);
})();
