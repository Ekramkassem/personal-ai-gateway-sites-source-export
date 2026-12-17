import gatewayWorker from "./dist/server/index.js";
import { createWorkerRouter } from "./src/router.mjs";

export default createWorkerRouter(gatewayWorker);
