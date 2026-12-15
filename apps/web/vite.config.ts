import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

function splitMolstarChunk(id: string): string | undefined {
  // 注意：不要把 molstar 内部子包拆成多个 chunk。它们之间互相 import，拆开后
  // 会出现「chunk 循环依赖 + 求值顺序错乱」——实测在 node22/vite7 的生产构建里
  // 启动即抛 `TypeError: Cannot read properties of undefined (reading 'Select')`，
  // 整个路由 chunk 加载失败（页面白屏）。统一打成一个 molstar chunk。
  if (id.includes('/node_modules/molstar/')) return 'molstar'
  return undefined
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
      'h264-mp4-encoder': resolve(
        __dirname,
        'node_modules/h264-mp4-encoder/embuild/dist/h264-mp4-encoder.web.js'
      )
    }
  },
  css: {
    preprocessorOptions: {
      less: {
        javascriptEnabled: true,
        additionalData: `@import "@/assets/styles/variables.less";`
      }
    }
  },
  server: {
    port: 3000,
    // 局域网访问：监听所有网卡，外部通过 http://10.202.2.228:3002 访问。
    host: '0.0.0.0',
    watch: {
      usePolling: true,
      interval: 1000
    },
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true
      }
    }
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          const molstarChunk = splitMolstarChunk(id)
          if (molstarChunk) return molstarChunk
          if (id.includes('/node_modules/echarts/')) return 'echarts'
          if (
            id.includes('/node_modules/ant-design-vue/') ||
            id.includes('/node_modules/@ant-design/icons-vue/')
          ) {
            return 'ant-design-vue'
          }
          if (
            id.includes('/node_modules/vue/') ||
            id.includes('/node_modules/vue-router/') ||
            id.includes('/node_modules/pinia/')
          ) {
            return 'vue-vendor'
          }
        }
      }
    }
  }
})
