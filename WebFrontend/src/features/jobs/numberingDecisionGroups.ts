import type { components } from "../../generated/api";
import type { Decision } from "./decisionInbox";

export type NumberingPreview=components["schemas"]["SourceNumberingPreview"];
type Pair=components["schemas"]["SourceNumberingPair"];
type Proposal=components["schemas"]["SourceNumberingProposal"];
export type NumberingCard={members:Decision[];proposal?:Proposal};

function matches(row:Decision,pair:Pair){
  return !pair.alreadyConfirmed && row.numberingEpisodeId===pair.episodeId
    && row.season===pair.targetSeason && row.episode===pair.targetEpisode;
}

// Presentation only: never generate a batch command, expand a range, cross a
// cursor, or group just because tasks share a title/season/nearby numbers.
export function numberingCards(rows:Decision[],previews:ReadonlyMap<number,NumberingPreview>):NumberingCard[]{
  const cards:NumberingCard[]=[];
  for(let i=0;i<rows.length;i++){
    const first=rows[i];
    const eligible=(r:Decision)=>r.kind==="media" && r.reason==="episode_mapping" && !!r.subscriptionId
      && !!r.numberingEpisodeId && !!r.numberingTmdbId;
    const proposals=eligible(first)?previews.get(first.numberingTmdbId!)?.proposals??[]:[];
    const exact=(r:Decision)=>proposals.filter(p=>p.pairs.some(pair=>matches(r,pair)));
    const [p,...other]=exact(first);
    if(p && !other.length && p.pairs.length>=2){
      const members=rows.slice(i,i+p.pairs.length);
      const ordered=[...p.pairs].sort((a,b)=>a.targetEpisode-b.targetEpisode);
      if(members.length===p.pairs.length && new Set(members.map(r=>r.numberingEpisodeId)).size===members.length &&
         ordered.every((pair,j)=>!pair.alreadyConfirmed && pair.targetSeason===first.season &&
           (!j || pair.targetEpisode===ordered[j-1].targetEpisode+1) &&
           members.some(r=>matches(r,pair))) &&
         members.every(r=>eligible(r) && r.subscriptionId===first.subscriptionId && r.numberingTmdbId===first.numberingTmdbId &&
           exact(r).length===1 && exact(r)[0].token===p.token)){
        cards.push({members,proposal:p});i+=members.length-1;continue;
      }
    }
    cards.push({members:[first]});
  }
  return cards;
}
