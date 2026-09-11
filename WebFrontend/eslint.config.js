import js from "@eslint/js";
import tseslint from "typescript-eslint";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";

export default tseslint.config(
  {
    ignores: ["dist", "node_modules", "coverage", "playwright-report", "test-results"],
  },
  {
    // src 下是浏览器里跑的代码：组件、页面、hooks，用 browser 全局变量，
    // 并手动接入 React Hooks 的两条经典规则（不用插件自带的 recommended，
    // 那份预设还夹带了一堆 React Compiler 类规则）。
    files: ["src/**/*.{ts,tsx}"],
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    languageOptions: {
      globals: globals.browser,
    },
    plugins: {
      "react-hooks": reactHooks,
    },
    rules: {
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "warn",
    },
  },
  {
    // e2e 脚本和根部配置文件跑在 Node 里，用 Node 全局变量。
    files: ["e2e/**/*.ts", "*.config.ts", "*.config.js"],
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    languageOptions: {
      globals: globals.node,
    },
  },
  {
    files: ["**/*.{ts,tsx}"],
    rules: {
      // 2.4 已经把全部 any 换成了真实类型或 unknown，回到 error 防止再冒出来。
      "@typescript-eslint/no-explicit-any": "error",
      // 测试代码里早就在用下划线前缀表示「故意不用」（mock 函数签名占位、
      // 解构剔除某个字段），这里只是让规则认得这套既有约定，不是为了过
      // lint 去改写测试的写法。
      "@typescript-eslint/no-unused-vars": [
        "error",
        {
          argsIgnorePattern: "^_",
          varsIgnorePattern: "^_",
          caughtErrorsIgnorePattern: "^_",
          ignoreRestSiblings: true,
        },
      ],
    },
  },
);
