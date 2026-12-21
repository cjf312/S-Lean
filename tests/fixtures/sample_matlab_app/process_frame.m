function out = process_frame(raw, gain, calib)
%PROCESS_FRAME Apply gain and calibration to one acquired frame.
out = raw .* gain .* calib;
if any(isnan(out))
    out(isnan(out)) = 0;
end
end
