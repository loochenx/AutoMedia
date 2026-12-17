import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect,it } from "vitest";
import { ReviewNextLink } from "../components/ReviewNextLink";

function Route(){
  const location=useLocation();
  return <><span data-testid="address">{location.pathname + location.search}</span><ReviewNextLink/></>;
}

afterEach(cleanup);
it("下一项只走已加载的站内事项，保留待办上下文，不跳外站",()=>{
  render(<MemoryRouter initialEntries={[{pathname:"/jobs/media%3Afirst", state:{
    jobSearch:"view=reviews", reviewTrail:["//not-a-review.invalid","//[","/library/upgrades?run=plan&item=two","/jobs/media%3Athird"],
  }}]}><Route/></MemoryRouter>);
  const next=screen.getByRole("link",{name:"下一项"});
  expect(next).toHaveAttribute("href","/library/upgrades?run=plan&item=two");
  fireEvent.click(next);
  expect(screen.getByTestId("address")).toHaveTextContent("run=plan&item=two");
  fireEvent.click(screen.getByRole("link",{name:"下一项"}));
  expect(screen.getByTestId("address")).toHaveTextContent("/jobs/media%3Athird");
  expect(screen.queryByRole("link",{name:"下一项"})).toBeNull();
});
