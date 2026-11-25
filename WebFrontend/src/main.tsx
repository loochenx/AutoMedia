import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, RouterProvider } from "react-router-dom";
import { App, PageFailure } from "./App";
import { AuthProvider } from "./contexts/AuthContext";
import { JobTrackerProvider } from "./contexts/JobTrackerContext";
import { NavigationProvider } from "./contexts/NavigationContext";
import "./styles.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 15_000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

const router = createBrowserRouter([{
  path: "*",
  errorElement: <PageFailure />,
  element: <AuthProvider><NavigationProvider><JobTrackerProvider><App /></JobTrackerProvider></NavigationProvider></AuthProvider>,
}]);

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  </React.StrictMode>,
);
