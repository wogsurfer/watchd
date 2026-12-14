/// <reference path="../.astro/types.d.ts" />
/// <reference types="astro/client" />

declare namespace App {
  interface Locals {
    /** The signed-in account, as /auth/me returns it (set by the middleware). */
    user: import("./lib/api").UserProfile | null;
    token: string | undefined;
  }
}
