import { createApp } from "vue";
import { createPinia } from "pinia";
import ElementPlus from "element-plus";
import "element-plus/dist/index.css";

import App from "./App.vue";
import { setUnauthorizedHandler } from "./api/client";
import { router } from "./router";
import { useAuthStore } from "./stores/auth";

const app = createApp(App);
const pinia = createPinia();
app.use(pinia);
app.use(router);
app.use(ElementPlus);

setUnauthorizedHandler(() => {
  const auth = useAuthStore(pinia);
  auth.setSession(null);
  if (router.currentRoute.value.path !== "/login") {
    void router.push({ path: "/login", query: { next: router.currentRoute.value.fullPath } });
  }
});

app.mount("#app");
