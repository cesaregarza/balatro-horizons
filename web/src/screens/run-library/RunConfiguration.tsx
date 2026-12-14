import options from "../../../../src/balatro_horizons/run_options.json";

export const gameChoiceLabel = (value: string) => value.charAt(0) + value.slice(1).toLowerCase();

export function StakeSelect({ value, onChange, disabled }: {
  value: string; onChange: (value: string) => void; disabled?: boolean;
}) {
  return <label>Stake<select aria-label="Stake (difficulty)" value={value}
    onChange={(event) => onChange(event.target.value)} disabled={disabled}>
    {options.stakes.map((stake, i) => <option key={stake} value={stake}>
      {gameChoiceLabel(stake)} · {i + 1} of {options.stakes.length}
    </option>)}
  </select></label>;
}

export function RunConfiguration({ deck, stake, onDeck, onStake, disabled }: {
  deck: string;
  stake: string;
  onDeck: (value: string) => void;
  onStake: (value: string) => void;
  disabled: boolean;
}) {
  return <div className="form-row">
    <label>Deck<select aria-label="Deck" value={deck} onChange={(event) => onDeck(event.target.value)} disabled={disabled}>
      {options.decks.map((value) => <option key={value} value={value}>{gameChoiceLabel(value)} Deck</option>)}
    </select></label>
    <StakeSelect value={stake} onChange={onStake} disabled={disabled} />
  </div>;
}
