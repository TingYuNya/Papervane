FROM node:22-alpine

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY index.html tsconfig*.json vite.config.ts vitest.config.ts ./
COPY src ./src
COPY public ./public
EXPOSE 5173
CMD ["./node_modules/.bin/vite", "--host", "0.0.0.0"]
