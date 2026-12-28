import { Button } from "@/components/ui/button";
import { useLayoutEffect, useRef } from "react";
import { Link, useLocation } from "react-router-dom";
import type { JobDetail } from "../../../types";
import { subscriptionUrl } from "../presentation";
import { jobSubscriptionVisit, subscriptionReadHref } from "../jobSubscriptionVisit";

export function JobSubscriptionLink({job}: {job: JobDetail}) {
  const location = useLocation();
  const link = useRef<HTMLAnchorElement>(null);
  const marker = location.key + "|" + job.id;
  useLayoutEffect(() => {
    if (location.state?.focusJobSubscription !== job.id && window.history.state?.amJobSubscriptionFocus !== marker) return;
    const disclosure = link.current?.closest("details");
    if (disclosure) disclosure.open = true;
    link.current?.focus();
  }, [location.key, location.state, marker, job.id]);
  const episode = job.season != null && job.episode != null ? job.season + "x" + job.episode : null;
  return <Button asChild variant="ghost"><Link ref={link} className="button-link quiet" to={subscriptionReadHref(location.state?.subscriptionBack, job.subscriptionId || "", episode, subscriptionUrl(job))}
    state={jobSubscriptionVisit(job.id, job.subscriptionId || "", episode, location.state, location.search)}
    onClick={event => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      // Store a focus hint on the originating entry only. Native Back after a
      // hard reload works without a global last-visited task or a new entry.
      try {
        window.history.replaceState({...window.history.state, amJobSubscriptionFocus:marker}, "");
      } catch {
        // Browsers may restrict history writes. The link and explicit return still work.
      }
    }}>查看订阅</Link></Button>;
}
