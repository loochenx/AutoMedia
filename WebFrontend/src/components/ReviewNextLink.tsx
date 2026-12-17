import { Link, useLocation } from "react-router-dom";

type ReviewNavigation = {jobSearch?:string;reviewTrail?:unknown};

function reviewPath(value:unknown): value is string {
  if(typeof value!=="string" || value.length>1200 || !value.startsWith("/") || value.includes("\\")) return false;
  try {
    const url=new URL(value,"https://internal.invalid");
    if(url.origin!=="https://internal.invalid" || url.hash) return false;
    // These routes only load the review, never submit an action.
    return url.pathname==="/library/upgrades" || /^\/(jobs|subscriptions)\/[a-zA-Z0-9%_:-]+$/.test(url.pathname);
  } catch {
    return false;
  }
}

export function ReviewNextLink(){
  const {state}=useLocation() as {state:ReviewNavigation|null};
  if(!Array.isArray(state?.reviewTrail)) return null;
  const remaining=state.reviewTrail.slice(0,50).filter(reviewPath);
  const [next,...tail]=remaining;
  return next ? <Link to={next} state={{jobSearch:state.jobSearch,reviewTrail:tail}}>下一项</Link> : null;
}
