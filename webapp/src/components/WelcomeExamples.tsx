import { WELCOME_EXAMPLES } from "../lib/welcome";
import "./WelcomeExamples.css";

/**
 * Three starter prompts under the composer (#plan-13).
 *
 * They are plain buttons: text only, no boxes, keyboard-reachable by default.
 * A click fills the draft and focuses the textarea; it never calls `onSend`.
 */
export function WelcomeExamples({ onPick }: { onPick: (text: string) => void }) {
  return (
    <div className="welcome-examples">
      <span className="welcome-examples-label">Начните с примера:</span>
      <div className="welcome-examples-list">
        {WELCOME_EXAMPLES.map((example) => (
          <button
            key={example.text}
            type="button"
            className="welcome-example"
            title="Подставить в поле — отправка не запускается"
            onClick={() => onPick(example.text)}
          >
            {example.text}
          </button>
        ))}
      </div>
    </div>
  );
}
