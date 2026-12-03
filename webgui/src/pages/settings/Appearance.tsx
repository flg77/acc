// Appearance — the colour palette, light / dark, and a corporate logo
// (src/theme/branding.tsx).  Changes apply at once.  The colours are each
// person's own and stay in this browser, so a viewer may change them too.  The
// logo is the deployment's where the server keeps one (/api/branding — a
// ConfigMap on OpenShift): only an operator changes it, and everyone sees it.

import { useRef, useState } from "react";
import type { ChangeEvent } from "react";
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  CardTitle,
  Form,
  FormGroup,
  Title,
  ToggleGroup,
  ToggleGroupItem,
} from "@patternfly/react-core";
import { removeServerLogo, setServerLogo } from "../../api/client";
import { useEnvironment } from "../../shell/EnvironmentContext";
import { DEFAULT_BRANDING, PRESETS, paletteOf, useBranding } from "../../theme/branding";
import type { Appearance, Palette } from "../../theme/branding";

const LOGO_TYPES = ["image/png", "image/jpeg", "image/svg+xml", "image/webp"];
const LOGO_MAX_BYTES = 512 * 1024;

function Swatches({ p }: { p: Palette }) {
  return (
    <span className="acc-swatches" aria-hidden="true">
      <i style={{ background: p.light }} />
      <i style={{ background: p.brand }} />
      <i style={{ background: p.dark }} />
    </span>
  );
}

export function AppearancePage() {
  const { branding, setBranding, server, refreshServer, logo } = useBranding();
  const { who } = useEnvironment();
  // The server keeps the logo for everyone: an operator changes it there.
  const shared = !!server?.stored;
  const canChangeLogo = !shared || who?.role !== "viewer";
  const [error, setError] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const current = paletteOf(branding);

  const choosePalette = (id: string) =>
    setBranding({
      ...branding,
      palette: id,
      // "Custom" starts from what is on screen, not from scratch.
      custom: id === "custom" && branding.palette !== "custom" ? { ...current } : branding.custom,
    });

  const setCustom = (key: keyof Palette, value: string) =>
    setBranding({ ...branding, palette: "custom", custom: { ...branding.custom, [key]: value } });

  const onLogo = (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    if (!LOGO_TYPES.includes(file.type)) {
      setError(`${file.name}: use a PNG, JPEG, SVG or WebP image.`);
      return;
    }
    if (file.size > LOGO_MAX_BYTES) {
      setError(`${file.name} is ${Math.round(file.size / 1024)} KB — the limit is 512 KB.`);
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setError(null);
      changeLogo(String(reader.result));
    };
    reader.onerror = () => setError(`${file.name} could not be read.`);
    reader.readAsDataURL(file);
  };

  const changeLogo = (next: string | null) => {
    if (!shared) {
      setBranding({ ...branding, logo: next });
      return;
    }
    (next ? setServerLogo(next) : removeServerLogo())
      .then(refreshServer)
      .catch((e) => setError(String(e)));
  };

  const options = [...PRESETS.map((p) => ({ id: p.id, name: p.name, p: p as Palette })), { id: "custom", name: "Custom", p: branding.custom }];

  return (
    <div className="acc-page">
      <Title headingLevel="h1" size="2xl">
        Appearance
      </Title>
      <p className="acc-source">
        The colours and light / dark are kept in this browser only — each person chooses their own.
      </p>

      <Card>
        <CardHeader>
          <CardTitle>Colour palette</CardTitle>
        </CardHeader>
        <CardBody>
          <div className="acc-palettes" role="radiogroup" aria-label="Colour palette">
            {options.map(({ id, name, p }) => (
              <Card key={id} id={`palette-${id}`} isSelectable isCompact isSelected={branding.palette === id}>
                <CardHeader
                  selectableActions={{
                    selectableActionId: `palette-${id}-radio`,
                    selectableActionAriaLabelledby: `palette-${id}-name`,
                    name: "palette",
                    variant: "single",
                    isChecked: branding.palette === id,
                    onChange: () => choosePalette(id),
                  }}
                >
                  <CardTitle id={`palette-${id}-name`}>{name}</CardTitle>
                </CardHeader>
                <CardBody>
                  <Swatches p={p} />
                  <div
                    className="acc-palette-strip"
                    style={{ background: `linear-gradient(90deg, ${p.light}, ${p.brand}, ${p.dark})` }}
                  />
                </CardBody>
              </Card>
            ))}
          </div>

          {branding.palette === "custom" && (
            <Form isHorizontal style={{ marginBlockStart: "var(--pf-t--global--spacer--lg)" }}>
              {(
                [
                  ["brand", "Brand", "buttons, the current section, the environment bar"],
                  ["light", "Light", "links and highlights on dark"],
                  ["dark", "Dark", "links on light, hover"],
                ] as const
              ).map(([key, label, use]) => (
                <FormGroup key={key} label={label} fieldId={`custom-${key}`}>
                  <input
                    id={`custom-${key}`}
                    type="color"
                    value={branding.custom[key]}
                    onChange={(e) => setCustom(key, e.target.value)}
                  />{" "}
                  <code>{branding.custom[key]}</code> <span className="acc-source">— {use}</span>
                </FormGroup>
              ))}
            </Form>
          )}
        </CardBody>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Light or dark</CardTitle>
        </CardHeader>
        <CardBody>
          <ToggleGroup aria-label="Light or dark">
            {(
              [
                ["dark", "Dark"],
                ["light", "Light"],
                ["system", "Follow the system"],
              ] as [Appearance, string][]
            ).map(([value, text]) => (
              <ToggleGroupItem
                key={value}
                text={text}
                buttonId={`appearance-${value}`}
                isSelected={branding.appearance === value}
                onChange={() => setBranding({ ...branding, appearance: value })}
              />
            ))}
          </ToggleGroup>
        </CardBody>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Corporate logo</CardTitle>
        </CardHeader>
        <CardBody className="acc-page">
          <p className="acc-source">
            {shared
              ? `Kept by the server for everyone (${server!.where})`
              : "Kept in this browser only"}
            {!server?.reason && "."}
            {server?.reason && ` — ${server.reason}.`}
          </p>
          <div className="acc-logo-preview">
            {logo ? (
              <img className="acc-brand__logo" src={logo} alt="Corporate logo" />
            ) : (
              <span className="acc-source">No logo — the masthead shows the ACC mark.</span>
            )}
          </div>
          <p className="acc-source">
            Shown in the masthead beside “ACC”, at most 32 px high. PNG, JPEG, SVG or WebP, up to 512 KB;
            a transparent background works on both light and dark.
          </p>
          {error && <Alert variant="danger" isInline isPlain title={error} />}
          <div className="acc-gated">
            <div>
              <input ref={fileInput} type="file" accept={LOGO_TYPES.join(",")} hidden onChange={onLogo} />
              <Button variant="secondary" isDisabled={!canChangeLogo} onClick={() => fileInput.current?.click()}>
                {logo ? "Replace logo…" : "Upload logo…"}
              </Button>{" "}
              {logo && canChangeLogo && (
                <Button variant="link" onClick={() => changeLogo(null)}>
                  Remove logo
                </Button>
              )}
            </div>
            {!canChangeLogo && (
              <span className="acc-gated__reason">Only an operator changes the shared logo.</span>
            )}
          </div>
        </CardBody>
      </Card>

      <div>
        <Button variant="link" isInline onClick={() => setBranding(DEFAULT_BRANDING)}>
          Back to the default look
        </Button>
      </div>
    </div>
  );
}
