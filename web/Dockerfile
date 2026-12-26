FROM node:22-slim AS build
WORKDIR /srv
RUN npm install -g pnpm@11.25.0
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml* ./
RUN pnpm install --frozen-lockfile
COPY . .
# Rewrites are fixed at build time. Behind a load balancer /api never reaches this server.
ARG API_URL=http://api:8100
ENV API_URL=$API_URL
RUN pnpm build

FROM node:22-slim
WORKDIR /srv
ENV NODE_ENV=production PORT=3100 HOSTNAME=0.0.0.0
COPY --from=build /srv/.next/standalone ./
COPY --from=build /srv/.next/static ./.next/static
USER node
EXPOSE 3100
CMD ["node", "server.js"]
